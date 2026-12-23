"""Admission, per-chat serial queues and dispatch of Telegram updates to handlers."""

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from telegram import Update
from telegram.error import BadRequest, Forbidden, TelegramError

from bridge.core.alerts import Alerter
from bridge.core.config import AppConfig
from bridge.core.limits import DailyLimitError, Throttle, UserRateLimiter
from bridge.core.logging import log_context, new_correlation_id
from bridge.core.router import Route, Router
from bridge.core.telegram_api import TelegramAPI
from bridge.core.updates import Command, Edit, Incoming, Notice, Outgoing, Reply, from_update
from bridge.handlers.base import ScheduledJob
from bridge.storage.core_repo import CoreRepository

log = logging.getLogger(__name__)

FAILED_TEXT = "Sorry, something went wrong while handling that. Please try again."
TIMEOUT_TEXT = "Sorry, that took too long and was cancelled. Please try again."
RATE_TEXT = "You're sending messages faster than I can handle. I'll ignore new ones for a bit."
DAILY_TEXT = "This group reached today's limit for AI requests. I'll be back tomorrow."
_GROUP_CHATS = frozenset({"group", "supergroup"})
# Telegram sends album parts as separate updates within milliseconds of each other, sometimes
# split across two getUpdates responses; once its worker picks it up, an album closes this long
# after its last part.
ALBUM_WINDOW_S = 1.5
ALBUM_MAX_PARTS = 10  # the Bot API's media group limit
# A single failure is noise (a bad photo, a model hiccup); this many in the window is an alert.
REPEATED_FAILURES = 3
REPEATED_WITHIN_S = 15 * 60

AlbumKey = tuple[int, int | None, str]


class _Album:
    """Parts of one media group, handled as a single message once no part arrived for a while.

    The window only runs once the worker picks the album up: while it waits in a full queue or
    behind a long model call (live or on replay), every later part still joins it. While intake
    is held back by any full queue, the window does not run out either.
    """

    def __init__(
        self,
        first: Incoming,
        on_close: Callable[["_Album"], None],
        held: Callable[[], bool],
    ) -> None:
        self.parts = [first]
        self.closed = asyncio.Event()
        self._on_close = on_close
        self._held = held
        self._timer: asyncio.TimerHandle | None = None

    def add(self, part: Incoming) -> bool:
        """Join the album; False once it closed, so the part becomes a message of its own."""
        if self.closed.is_set():
            return False
        self.parts.append(part)
        if len(self.parts) >= ALBUM_MAX_PARTS:
            self._close()
        elif self._timer is not None:
            self._restart()
        return True

    async def wait(self) -> None:
        """Called by the worker: start the window and return once the album closed."""
        if not self.closed.is_set():
            self._restart()
        await self.closed.wait()

    def rearm(self) -> None:
        """Give a running window its full length again (intake was just released)."""
        if self._timer is not None and not self.closed.is_set():
            self._restart()

    def _restart(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        self._timer = asyncio.get_running_loop().call_later(ALBUM_WINDOW_S, self._expire)

    def _expire(self) -> None:
        # Later parts cannot be admitted while intake waits for room, so they may still come.
        if self._held():
            self._restart()
        else:
            self._close()

    def _close(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        if not self.closed.is_set():
            self.closed.set()
            self._on_close(self)

    def merged(self) -> Incoming:
        # The caption usually sits on one part only; the first non-empty one wins.
        first = self.parts[0]
        return replace(
            first,
            text=next((p.text for p in self.parts if p.text), None),
            photos=tuple(photo for p in self.parts for photo in p.photos),
            documents=tuple(doc for p in self.parts for doc in p.documents),
        )


@dataclass(frozen=True)
class _Job:
    incoming: Incoming
    route: Route
    correlation_id: str
    album: _Album | None = None


class Bridge:
    def __init__(
        self,
        telegram: TelegramAPI,
        router: Router,
        repo: CoreRepository,
        config: AppConfig,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._telegram = telegram
        self.alerts = Alerter(telegram, config.admin_chat_id, clock)
        # Messages sent before this are backlog from downtime, not live traffic.
        self._started_at = datetime.now(UTC)
        self._router = router
        self._repo = repo
        self._config = config
        limits = config.limits
        self._rate = UserRateLimiter(limits.user_burst, limits.user_per_minute, clock)
        self._rate_notice = Throttle()
        self._daily_notice = Throttle()
        self._clock = clock
        self._forbidden_logged = Throttle()
        # Supergroups migrated from a configured group: never left, never routed until configured.
        self._migrated = repo.migrated_chats()
        self._queues: dict[tuple[int, int | None], asyncio.Queue[_Job]] = {}
        self._workers: dict[tuple[int, int | None], asyncio.Task[None]] = {}
        self._albums: dict[AlbumKey, _Album] = {}
        self._jobs: list[asyncio.Task[None]] = []
        # Albums whose first part was rate limited: later parts are dropped, not handled alone.
        self._rejected_albums: dict[AlbumKey, asyncio.TimerHandle] = {}
        # Admits waiting for room in a full queue; album windows do not run out meanwhile.
        self._intake_blocked = 0
        self._draining = False
        self._stop_jobs = asyncio.Event()

    async def receive(self, updates: Sequence[Update], next_offset: int) -> None:
        """Persist a fetched batch, confirm it to Telegram via the offset, then admit it."""
        payloads = [(u.update_id, json.dumps(u.to_dict())) for u in updates]
        fresh = set(self._repo.stash(payloads, next_offset))
        for update in updates:
            if update.update_id in fresh:
                await self.admit(update)

    async def replay_pending(self) -> int:
        """Admit updates stored before a restart, oldest first; dead-letter unparsable ones."""
        admitted = 0
        for update_id, payload in self._repo.pending():
            try:
                update = Update.de_json(json.loads(payload), None)
            except Exception as exc:
                # One bad row must not block every start; keep it for inspection and move on.
                log.error(
                    "update.dead_lettered",
                    extra={"update_id": update_id, "error": type(exc).__name__},
                )
                self._repo.dead_letter(update_id)
                continue
            await self.admit(update, backlog=True)
            admitted += 1
        return admitted

    async def admit(self, update: Update, *, backlog: bool = False) -> None:
        """Queue an update for its chat; waits for room, so a full queue holds back intake."""
        correlation_id = new_correlation_id()
        with log_context(correlation_id=correlation_id, update_id=update.update_id):
            migration = _migration(update)
            if migration is not None:
                self._on_migration(*migration)
                self._complete(update.update_id)
                return
            incoming = from_update(update)
            if incoming is None:
                log.info("update.ignored")
                self._complete(update.update_id)
                return
            backlog = backlog or (
                incoming.sent_at is not None and incoming.sent_at < self._started_at
            )
            with log_context(chat_id=incoming.chat_id, user_id=incoming.user_id):
                await self._admit(incoming, correlation_id, backlog=backlog)

    async def _admit(self, incoming: Incoming, correlation_id: str, *, backlog: bool) -> None:
        route = await self._authorize(incoming)
        if route is None or incoming.user_id is None:
            self._complete(incoming.update_id)
            await self._stop_spinner(incoming)
            return
        album_key = _album_key(incoming)
        open_album = self._albums.get(album_key) if album_key else None
        if open_album is not None and open_album.add(incoming):
            # Already queued with its first part; at most once still holds since every part's
            # update is completed together when the album is handled.
            log.info("update.album_part", extra={"parts": len(open_album.parts)})
            return
        if album_key is not None and album_key in self._rejected_albums:
            log.warning("update.rate_limited", extra={"album_part": True})
            self._reject_album(album_key)
            self._complete(incoming.update_id)
            return
        # Backlog was sent at a normal pace and queued up while we were down: never drop it.
        if not backlog and not await self._within_rate(incoming, incoming.user_id):
            if album_key is not None:
                self._reject_album(album_key)
            return
        if incoming.kind == "callback_query":
            # Button presses only touch the handler's DB: answered now, never behind a model call.
            await self._run(_Job(incoming, route, correlation_id))
            return
        queue = self._queue_for(incoming.queue_key)
        album = None
        if album_key is not None:
            album = self._albums[album_key] = _Album(
                incoming, self._forget_album(album_key), lambda: self._intake_blocked > 0
            )
        job = _Job(incoming, route, correlation_id, album)
        if queue.full():
            log.info("update.backpressure", extra={"queue_size": queue.maxsize})
            await self._put_blocked(queue, job)
        else:
            queue.put_nowait(job)
        log.info("update.queued", extra={"handler": route.group.handler, "backlog": backlog})

    async def _within_rate(self, incoming: Incoming, user_id: int) -> bool:
        allowed = self._rate.allow(incoming.chat_id, user_id)
        notify = self._rate_notice.first_rejection((incoming.chat_id, user_id), allowed)
        if not allowed:
            log.warning("update.rate_limited")
            self._complete(incoming.update_id)
            await self._stop_spinner(incoming)
            if notify:
                await self._send(incoming, [Reply(RATE_TEXT, incoming.message_id)])
        return allowed

    async def _authorize(self, incoming: Incoming) -> Route | None:
        """The allowlist: anything that fails here never reaches a handler or the model."""
        if incoming.chat_type == "private" and incoming.user_id not in self._config.admin_user_ids:
            log.warning("update.rejected", extra={"reason": "private_not_admin"})
            return None
        route = self._router.resolve(incoming.chat_id, incoming.thread_id)
        if route is None:
            known = (
                self._router.knows_chat(incoming.chat_id)
                or incoming.chat_id in self._migrated
                or incoming.chat_id == self._config.admin_chat_id
            )
            log.warning(
                "update.rejected", extra={"reason": "unroutable" if known else "unknown_chat"}
            )
            if not known and incoming.chat_type in _GROUP_CHATS:
                await self._leave(incoming.chat_id)
            return None
        if incoming.user_id not in route.group.allowed_users:
            log.warning("update.rejected", extra={"reason": "unknown_user"})
            return None
        return route

    def _on_migration(self, old_chat_id: int, new_chat_id: int) -> None:
        ids = {"old_chat_id": old_chat_id, "new_chat_id": new_chat_id}
        if self._router.knows_chat(new_chat_id):
            log.info("chat.migrated", extra=ids)
            return
        if self._router.knows_chat(old_chat_id):
            self._migrated.add(new_chat_id)
            self._repo.add_migrated_chat(new_chat_id, old_chat_id)
        # Never leave here: the new supergroup is the operator's own group under a new id.
        log.warning(
            "chat.migrated",
            extra={**ids, "action": "set chat_id to new_chat_id in groups.yaml and restart"},
        )

    async def _put_blocked(self, queue: asyncio.Queue[_Job], job: _Job) -> None:
        # Waits for room: the poller stops fetching and Telegram holds later updates.
        # shortcut: a full queue also holds back other chats; per-chat intake if that bites.
        self._intake_blocked += 1
        try:
            await queue.put(job)
        finally:
            self._intake_blocked -= 1
        if self._intake_blocked == 0:
            # Parts held back with intake arrive now: every open window starts over.
            for album in self._albums.values():
                album.rearm()
            for key in list(self._rejected_albums):
                self._reject_album(key)

    def _reject_album(self, key: AlbumKey) -> None:
        # Each dropped part extends the window, like a part joining an open album.
        old = self._rejected_albums.get(key)
        if old is not None:
            old.cancel()
        self._rejected_albums[key] = asyncio.get_running_loop().call_later(
            ALBUM_WINDOW_S, self._expire_rejected, key
        )

    def _expire_rejected(self, key: AlbumKey) -> None:
        if self._intake_blocked:
            self._reject_album(key)
        else:
            self._rejected_albums.pop(key, None)

    def _forget_album(self, key: AlbumKey) -> Callable[[_Album], None]:
        def forget(album: _Album) -> None:
            if self._albums.get(key) is album:
                del self._albums[key]

        return forget

    def _queue_for(self, key: tuple[int, int | None]) -> asyncio.Queue[_Job]:
        queue = self._queues.get(key)
        if queue is None:
            queue = self._queues[key] = asyncio.Queue(self._config.limits.queue_size)
            self._workers[key] = asyncio.create_task(self._work(queue), name=f"chat-{key}")
        return queue

    async def _work(self, queue: asyncio.Queue[_Job]) -> None:
        while True:
            job = await queue.get()
            if self._draining:
                # Not started, so it stays in the inbox and replays on the next start.
                queue.task_done()
                continue
            try:
                await self._run(job)
            finally:
                queue.task_done()

    async def _run(self, job: _Job) -> None:
        inc = job.incoming
        try:
            with log_context(
                correlation_id=job.correlation_id,
                update_id=inc.update_id,
                chat_id=inc.chat_id,
                user_id=inc.user_id,
                handler=job.route.group.handler,
            ):
                await self._process(job)
        except Exception:
            # The update stays in the inbox and is retried on the next start.
            log.exception("worker.job_failed")

    async def _process(self, job: _Job) -> None:
        inc, route, parts = job.incoming, job.route, [job.incoming]
        if job.album is not None:
            # Queued in order with its first part; waits here so later parts can still join.
            await job.album.wait()
            inc, parts = job.album.merged(), job.album.parts
        started = time.monotonic()
        try:
            async with asyncio.timeout(self._config.limits.message_timeout_s):
                if inc.kind == "callback_query":
                    replies = await route.handler.handle_callback(inc)
                else:
                    replies = await route.handler.handle_message(inc)
        except TimeoutError:
            log.warning("handler.timeout")
            replies = [Reply(TIMEOUT_TEXT, inc.message_id)]
            # A hung CLI or an expired OAuth token shows up as timeouts, not exceptions.
            self._alert_repeated(f"handler.failed:{route.group.name}", route.group.name, "messages")
        except DailyLimitError as exc:
            log.warning("handler.daily_limit", extra={"group": route.group.name})
            notify = self._daily_notice.first_rejection((route.group.name, exc.day), allowed=False)
            replies = [Reply(DAILY_TEXT, inc.message_id)] if notify else []
            # Once per group and day: the hourly alert cooldown alone would repeat it all day.
            if notify:
                self.alerts.alert(
                    f"daily_limit:{route.group.name}:{exc.day}",
                    f"Group {route.group.name} used its {exc.cap} model calls for {exc.day}; "
                    "the bot answers again after local midnight.",
                )
        except Exception:
            # Isolates handler bugs: the chat gets a generic reply and polling continues.
            log.exception("handler.failed")
            replies = [Reply(FAILED_TEXT, inc.message_id)]
            self._alert_repeated(f"handler.failed:{route.group.name}", route.group.name, "messages")
        # Completed before sending: a crash now loses a reply instead of sending it twice.
        self._complete(*(part.update_id for part in parts))
        log.info(
            "handler.done",
            extra={
                "replies": len(replies),
                "duration_ms": round((time.monotonic() - started) * 1000),
            },
        )
        if inc.callback_id is not None:
            notice = next((r.text for r in replies if isinstance(r, Notice)), None)
            await self._answer_callback(inc.callback_id, notice)
        await self._send(inc, replies)

    def _complete(self, *update_ids: int) -> None:
        # One transaction for an album: a crash between parts must not replay the rest alone.
        if self._repo.complete_many(update_ids) < len(update_ids):
            log.warning("update.already_processed")

    async def _send(self, inc: Incoming, replies: Sequence[Outgoing]) -> None:
        await self._deliver(inc.chat_id, inc.thread_id, replies)

    async def _deliver(self, chat_id: int, thread_id: int | None, out: Sequence[Outgoing]) -> None:
        for item in out:
            try:
                match item:
                    case Reply():
                        message_id = await self._telegram.send(chat_id, thread_id, item)
                        if item.on_sent is not None:
                            self._sent(item.on_sent, message_id)
                    case Edit():
                        await self._telegram.edit(chat_id, item.message_id, item.text)
                    case Notice():
                        pass  # answered together with the callback query
            except BadRequest as exc:
                # A refresh that changes nothing (a repeated press) is not a lost reply.
                if "message is not modified" not in str(exc).lower():
                    log.error("reply.failed", extra={"error": type(exc).__name__})
            except Forbidden as exc:
                # The bot was removed: a job retrying every minute must not flood the log.
                day = int(self._clock() // 86400)
                if self._forbidden_logged.first_rejection((chat_id, day), allowed=False):
                    log.error("reply.failed", extra={"error": type(exc).__name__})
            except TelegramError as exc:
                # shortcut: no resend; add an outbox with retry if lost replies show up in logs.
                log.error("reply.failed", extra={"error": type(exc).__name__})

    def _sent(self, hook: Callable[[int], None], message_id: int) -> None:
        try:
            hook(message_id)
        except Exception:
            # The message is out; a failed bookkeeping hook must not stop the remaining replies.
            log.exception("reply.on_sent_failed")

    async def register_commands(self) -> None:
        """Show each chat's handler commands in Telegram's menu; a failure only costs the menu."""
        by_chat: dict[int, dict[str, Command]] = {}
        for route in self._router.routes():
            menu = by_chat.setdefault(route.group.chat_id, {})
            for command in route.handler.commands():
                # Telegram scopes commands per chat, not per topic: the first route's entry wins.
                menu.setdefault(command.name, command)
        for chat_id, menu in by_chat.items():
            if not menu:
                continue
            try:
                await self._telegram.set_commands(chat_id, tuple(menu.values()))
            except TelegramError as exc:
                log.error("commands.register_failed", extra={"error": type(exc).__name__})

    def start_jobs(self) -> None:
        """Run every handler's scheduled jobs until drain()."""
        for route in self._router.routes():
            for job in route.handler.scheduled_jobs():
                name = f"job-{route.group.name}-{job.name}"
                self._jobs.append(asyncio.create_task(self._run_job(route, job), name=name))

    async def _run_job(self, route: Route, job: ScheduledJob) -> None:
        group = route.group
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_jobs.wait(), job.every.total_seconds())
            if self._stop_jobs.is_set():
                return
            with log_context(
                correlation_id=new_correlation_id(), handler=group.handler, job=job.name
            ):
                try:
                    async with asyncio.timeout(self._config.limits.message_timeout_s):
                        out = await job.run()
                except Exception:
                    # Retried on the next tick; one bad run must not end the schedule.
                    log.exception("job.failed")
                    key = f"job.failed:{group.name}:{job.name}"
                    self._alert_repeated(key, group.name, job.name)
                    continue
                await self._deliver(group.chat_id, group.thread_id, out)

    def _alert_repeated(self, key: str, group: str, what: str) -> None:
        self.alerts.alert(
            key,
            f"Group {group}: {what} failed {REPEATED_FAILURES} times within "
            f"{REPEATED_WITHIN_S // 60} min. Details: journalctl --user -u tg-bridge",
            times=REPEATED_FAILURES,
            within_s=REPEATED_WITHIN_S,
        )

    async def _stop_spinner(self, incoming: Incoming) -> None:
        # A rejected button press is still answered, or the client spins until it times out.
        if incoming.callback_id is not None:
            await self._answer_callback(incoming.callback_id)

    async def _answer_callback(self, callback_id: str, text: str | None = None) -> None:
        try:
            await self._telegram.answer_callback(callback_id, text)
        except TelegramError as exc:
            log.error("callback.answer_failed", extra={"error": type(exc).__name__})

    async def _leave(self, chat_id: int) -> None:
        try:
            await self._telegram.leave_chat(chat_id)
        except TelegramError as exc:
            log.error("chat.leave_failed", extra={"error": type(exc).__name__})
            return
        log.warning("chat.left")

    async def join(self) -> None:
        """Wait until every queued job has been handled."""
        await asyncio.gather(*(q.join() for q in self._queues.values()))

    async def drain(self, grace_s: float) -> bool:
        """Finish in-flight jobs for up to grace_s; queued ones are not started and replay later."""
        self._draining = True
        # A job run is let finish with its edits sent: cut short, it could leave a meal
        # confirmed while its message still shows the buttons.
        self._stop_jobs.set()
        jobs = asyncio.gather(*self._jobs, return_exceptions=True)
        try:
            await asyncio.wait_for(asyncio.gather(self.join(), jobs), timeout=grace_s)
            drained = True
        except TimeoutError:
            drained = False
        for worker in self._workers.values():
            worker.cancel()
        # Workers only end by cancellation; job errors are logged inside the loop.
        await asyncio.gather(*self._workers.values(), return_exceptions=True)
        log.info("bridge.drained", extra={"complete": drained})
        return drained


def _album_key(incoming: Incoming) -> AlbumKey | None:
    if incoming.media_group_id is None:
        return None
    return (incoming.chat_id, incoming.thread_id, incoming.media_group_id)


def _migration(update: Update) -> tuple[int, int] | None:
    """(old, new) chat ids when a group was upgraded to a supergroup, else None."""
    msg = update.message
    if msg is None:
        return None
    if msg.migrate_to_chat_id is not None:
        return msg.chat.id, msg.migrate_to_chat_id
    if msg.migrate_from_chat_id is not None:
        return msg.migrate_from_chat_id, msg.chat.id
    return None
