"""Calorie handler: photo or text in, one model call, a pending meal with buttons out."""

import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from bridge.core.config import ConfigError
from bridge.core.model import Image, ModelError
from bridge.core.updates import Command, Edit, Incoming, Notice, Outgoing, Reply
from bridge.handlers.base import HandlerDeps, ScheduledJob
from bridge.handlers.calorie import render
from bridge.handlers.calorie.estimate import (
    Clarify,
    MealDraft,
    OutOfScope,
    configured_intents,
    decide,
    estimate,
    estimate_correction,
    estimate_schema,
)
from bridge.handlers.calorie.photos import PhotoError, fetch
from bridge.storage.calorie_repo import (
    CalorieRepository,
    Correction,
    Meal,
    MealStatus,
    NewMeal,
    Preset,
    User,
)

log = logging.getLogger(__name__)

AUTO_CONFIRM_EVERY = timedelta(minutes=1)
# Checked every minute rather than slept until the time: a recap missed while the machine
# was off goes out on the first check after start, with no extra scheduler state.
RECAP_EVERY = timedelta(minutes=1)
WEEK_DAYS = 7
_CommandFn = Callable[[Incoming, User, str], Awaitable[Sequence[Outgoing]]]
_PRESET_NAME = re.compile(rf"^[a-z0-9][a-z0-9_-]{{0,{render.PRESET_NAME_MAX - 1}}}$")

_ACTION_STATUS: dict[str, MealStatus] = {
    render.ACTION_SAVE: "confirmed",
    render.ACTION_CANCEL: "deleted",
}


def _utcnow() -> datetime:
    return datetime.now(UTC)


class CalorieHandler:
    def __init__(self, deps: HandlerDeps, now: Callable[[], datetime] = _utcnow) -> None:
        group = deps.group
        if group.db is None:
            raise ConfigError(f"groups.{group.name}.db: required for the calorie handler")
        self._deps = deps
        self._settings = group.calorie
        self._schema = estimate_schema(configured_intents(group))
        self._model_id = deps.config.model_for(group)
        recap_at = self._settings.recap_at
        self._recap_at = None if recap_at is None else time.fromisoformat(recap_at)
        self._now = now
        # Its own file only: the handler never sees core.db or another handler's database.
        self._repo = CalorieRepository.open(group.db)
        self._commands: dict[str, _CommandFn] = {
            "today": self._today,
            "week": self._week,
            "target": self._target,
            "undo": self._undo,
            "save": self._save_preset,
            "eat": self._eat,
            "presets": self._presets,
            "delpreset": self._delete_preset,
        }

    async def handle_message(self, message: Incoming) -> Sequence[Outgoing]:
        if message.user_id is None or message.message_id is None:
            return []
        has_media = bool(message.photos) or bool(message.documents)
        text = (message.text or "").strip()
        if not has_media and not text:
            return []
        user = self._repo.ensure_user(
            message.user_id,
            message.user_name,
            self._settings.daily_target_kcal,
            self._deps.group.tz,
        )
        if not has_media and text.startswith("/"):
            # Commands are answered from the database alone, never with a model call.
            return await self._command(message, user, text)
        replied = self._replied_bot_meal(message)
        # A reply to a cancelled meal has nothing to correct: it is logged as a new meal.
        if replied is not None and replied.status != "deleted" and not has_media:
            return await self._correct(message, user, replied, text)
        stored = self._repo.meal_by_source(message.chat_id, message.message_id)
        if stored is not None and self._repo.revive_unseen(stored.id, self._now()):
            # Auto-confirm dropped it because its reply never went out: offer it again, fresh.
            log.info("calorie.unseen_revived", extra={"meal_id": stored.id})
            stored = replace(stored, status="pending")
        if stored is not None:
            # Replayed after a crash between saving and completing: reply without a second call.
            log.info("calorie.replayed", extra={"meal_id": stored.id})
            return [self._meal_reply(stored, user, message.message_id)]
        return [await self._estimate_reply(message, user, message.message_id)]

    async def _command(self, message: Incoming, user: User, text: str) -> Sequence[Outgoing]:
        head, _, arg = text.partition(" ")
        name, _, addressee = head[1:].partition("@")
        if addressee and addressee.casefold() != (self._deps.bot_username or "").casefold():
            # "/cmd@otherbot" belongs to another bot in the group.
            return []
        name = name.lower()
        run = self._commands.get(name)
        if run is None:
            return [Reply(render.OUT_OF_SCOPE_TEXT, message.message_id)]
        log.info("calorie.command", extra={"command": name})
        return await run(message, user, arg.strip())

    def _local_today(self, user: User) -> tuple[ZoneInfo, date]:
        tz = ZoneInfo(user.tz)
        return tz, self._now().astimezone(tz).date()

    async def _today(self, message: Incoming, user: User, _arg: str) -> Sequence[Outgoing]:
        tz, day = self._local_today(user)
        meals = self._repo.counted_meals(user.telegram_id, day, day, tz)
        target = user.daily_target_kcal
        return [
            Reply(render.today_text(meals, day=day, tz=tz, target_kcal=target), message.message_id)
        ]

    async def _week(self, message: Incoming, user: User, _arg: str) -> Sequence[Outgoing]:
        tz, today = self._local_today(user)
        first = today - timedelta(days=WEEK_DAYS - 1)
        totals: dict[date, float] = {}
        for meal in self._repo.counted_meals(user.telegram_id, first, today, tz):
            day = meal.eaten_at.astimezone(tz).date()
            totals[day] = totals.get(day, 0.0) + meal.total_kcal
        days = [(d, totals.get(d)) for d in (first + timedelta(days=n) for n in range(WEEK_DAYS))]
        target = user.daily_target_kcal
        return [Reply(render.week_text(days, target_kcal=target), message.message_id)]

    async def _target(self, message: Incoming, user: User, arg: str) -> Sequence[Outgoing]:
        kcal = int(arg) if arg.isdecimal() and len(arg) <= len(str(render.TARGET_MAX_KCAL)) else 0
        if not render.TARGET_MIN_KCAL <= kcal <= render.TARGET_MAX_KCAL:
            return [Reply(render.target_usage_text(user.daily_target_kcal), message.message_id)]
        self._repo.set_target(user.telegram_id, kcal)
        tz, day = self._local_today(user)
        total = self._repo.day_total_kcal(user.telegram_id, day, tz)
        return [Reply(render.target_set_text(kcal, total), message.message_id)]

    async def _undo(self, message: Incoming, user: User, _arg: str) -> Sequence[Outgoing]:
        if message.message_id is None:
            return []
        meal = self._repo.meal_undone_by(message.chat_id, message.message_id)
        if meal is not None:
            # Replayed after a crash: answer again instead of deleting the next meal.
            log.info("calorie.replayed", extra={"meal_id": meal.id})
        else:
            meal = self._repo.latest_meal(user.telegram_id, message.chat_id)
            if meal is None or not self._repo.undo_meal(meal, message.message_id):
                return [Reply(render.UNDO_NOTHING_TEXT, message.message_id)]
            log.info("calorie.meal_updated", extra={"meal_id": meal.id, "status": "deleted"})
        tz = ZoneInfo(user.tz)
        day = meal.eaten_at.astimezone(tz).date()
        total = self._repo.day_total_kcal(user.telegram_id, day, tz)
        out: list[Outgoing] = [
            Reply(
                render.undo_text(meal, day_total_kcal=total, target_kcal=user.daily_target_kcal),
                message.message_id,
            )
        ]
        if meal.bot_message_id is not None:
            # The meal's own message would otherwise still show it saved, or offer its buttons.
            out.append(Edit(meal.bot_message_id, render.CANCELLED_TEXT))
        return out

    async def _save_preset(self, message: Incoming, user: User, arg: str) -> Sequence[Outgoing]:
        name = arg.lower()
        if not _PRESET_NAME.match(name):
            return [Reply(render.PRESET_NAME_TEXT, message.message_id)]
        meal = self._replied_meal(message)
        if meal is None or meal.status == "deleted":
            return [Reply(render.SAVE_NEEDS_REPLY_TEXT, message.message_id)]
        if meal.telegram_id != user.telegram_id:
            return [Reply(render.SAVE_NOT_OWN_TEXT, message.message_id)]
        replaced = self._repo.save_preset(user.telegram_id, name, meal, self._now())
        preset = self._repo.preset(user.telegram_id, name)
        if preset is None:
            raise LookupError("preset missing after save")
        log.info("calorie.preset_saved", extra={"meal_id": meal.id, "replaced": replaced})
        return [Reply(render.preset_saved_text(preset, replaced=replaced), message.message_id)]

    def _replied_meal(self, message: Incoming) -> Meal | None:
        """The meal whose bot reply, or whose own source message, the message replies to."""
        target = message.reply_to_message_id
        if target is None:
            return None
        return self._repo.meal_by_bot_message(message.chat_id, target) or self._repo.meal_by_source(
            message.chat_id, target
        )

    async def _eat(self, message: Incoming, user: User, arg: str) -> Sequence[Outgoing]:
        name = arg.lower()
        if not _PRESET_NAME.match(name):
            return [Reply(render.PRESET_NAME_TEXT, message.message_id)]
        if message.message_id is None:
            return []
        stored = self._repo.meal_by_source(message.chat_id, message.message_id)
        if stored is not None:
            # Replayed after a crash: the meal is already logged.
            return [self._eaten_reply(stored, user, name, message.message_id)]
        preset = self._repo.preset(user.telegram_id, name)
        if preset is None:
            return [Reply(render.preset_missing_text(name), message.message_id)]
        meal = self._log_preset(preset, message, user.telegram_id, message.message_id)
        log.info("calorie.preset_eaten", extra={"meal_id": meal.id})
        return [self._eaten_reply(meal, user, name, message.message_id)]

    def _log_preset(
        self, preset: Preset, message: Incoming, telegram_id: int, source_message_id: int
    ) -> Meal:
        now = self._now()
        # The user chose a known menu, so it is saved at once; /undo takes it back.
        return self._repo.add_meal(
            NewMeal(
                telegram_id=telegram_id,
                chat_id=message.chat_id,
                eaten_at=message.sent_at or now,
                items=preset.items,
                assumptions=preset.assumptions,
                total_kcal=preset.total_kcal,
                protein_g=preset.protein_g,
                carbs_g=preset.carbs_g,
                fat_g=preset.fat_g,
                confidence=preset.confidence,
                photo_file_id=None,
                source_message_id=source_message_id,
            ),
            now,
            status="confirmed",
        )

    def _eaten_reply(self, meal: Meal, user: User, name: str, reply_to: int) -> Reply:
        return Reply(
            self._text(meal, user, render.preset_header(name)),
            reply_to,
            on_sent=lambda message_id: self._repo.set_bot_message(meal.id, message_id),
        )

    async def _presets(self, message: Incoming, user: User, _arg: str) -> Sequence[Outgoing]:
        presets = self._repo.presets(user.telegram_id)
        return [Reply(render.presets_text(presets), message.message_id)]

    async def _delete_preset(self, message: Incoming, user: User, arg: str) -> Sequence[Outgoing]:
        name = arg.lower()
        if not _PRESET_NAME.match(name):
            return [Reply(render.PRESET_NAME_TEXT, message.message_id)]
        if not self._repo.delete_preset(user.telegram_id, name):
            return [Reply(render.preset_missing_text(name), message.message_id)]
        return [Reply(render.preset_deleted_text(name), message.message_id)]

    def _replied_bot_meal(self, message: Incoming) -> Meal | None:
        if message.reply_to_message_id is None:
            return None
        return self._repo.meal_by_bot_message(message.chat_id, message.reply_to_message_id)

    async def _correct(
        self, message: Incoming, user: User, meal: Meal, text: str
    ) -> Sequence[Outgoing]:
        """A text reply to a meal's bot message: one model call, the same row updated."""
        reply_to = message.message_id
        if reply_to is None or meal.bot_message_id is None:
            return []
        if meal.telegram_id != user.telegram_id:
            log.info("calorie.correction_rejected", extra={"reason": "not_owner"})
            return [Reply(render.NOT_OWNER_CORRECT_TEXT, reply_to)]
        if self._repo.corrected_by(meal.id, reply_to):
            # Replayed after a crash between saving and completing: no second model call.
            log.info("calorie.replayed", extra={"meal_id": meal.id})
            return self._corrected(meal, user, reply_to)
        return await self._apply_correction(meal, user, text, reply_to)

    async def _apply_correction(
        self, meal: Meal, user: User, text: str, reply_to: int
    ) -> Sequence[Outgoing]:
        try:
            est = await estimate_correction(
                self._deps.model,
                model_id=self._model_id,
                schema=self._schema,
                items=meal.items,
                text=text,
            )
        except ModelError as exc:
            log.warning("calorie.estimate_failed", extra={"error": type(exc).__name__})
            return [Reply(render.ESTIMATE_FAILED_TEXT, reply_to)]
        decision = decide(est, self._settings.min_confidence)
        log.info(
            "calorie.correction_estimated",
            extra={"decision": type(decision).__name__, "items": len(est.items)},
        )
        match decision:
            case OutOfScope():
                return [Reply(render.OUT_OF_SCOPE_TEXT, reply_to)]
            case Clarify():
                return [Reply(render.CORRECT_CLARIFY_TEXT, reply_to)]
            case MealDraft():
                fix = Correction(
                    items=decision.items,
                    assumptions=decision.assumptions,
                    total_kcal=decision.total_kcal,
                    protein_g=decision.protein_g,
                    carbs_g=decision.carbs_g,
                    fat_g=decision.fat_g,
                    confidence=decision.confidence,
                    by_message_id=reply_to,
                )
                corrected = self._repo.correct_meal(meal.id, fix, self._now())
                if corrected is None:
                    # Cancelled while the model was answering.
                    return [Reply(render.ALREADY_DONE_TEXT, reply_to)]
                log.info("calorie.meal_corrected", extra={"meal_id": meal.id})
                return self._corrected(corrected, user, reply_to)

    def _corrected(self, meal: Meal, user: User, reply_to: int) -> Sequence[Outgoing]:
        if meal.bot_message_id is None:
            raise LookupError("corrected meal without a bot message")
        return [
            Edit(meal.bot_message_id, self._text(meal, user, render.CORRECTED_HEADER)),
            Reply(render.CORRECTED_TEXT, reply_to),
        ]

    async def _estimate_reply(self, message: Incoming, user: User, reply_to: int) -> Reply:
        """The message's single model call, and the reply rendered from its outcome."""
        try:
            images, file_id = await self._photos(message)
            est = await estimate(
                self._deps.model,
                model_id=self._model_id,
                schema=self._schema,
                text=(message.text or "").strip() or None,
                images=images,
            )
        except PhotoError as exc:
            log.info("calorie.photo_rejected", extra={"reason": exc.reason})
            return Reply(render.PHOTO_TEXT[exc.reason], reply_to)
        except ModelError as exc:
            log.warning("calorie.estimate_failed", extra={"error": type(exc).__name__})
            return Reply(render.ESTIMATE_FAILED_TEXT, reply_to)
        decision = decide(est, self._settings.min_confidence)
        log.info(
            "calorie.estimated",
            extra={
                "decision": type(decision).__name__,
                "items": len(est.items),
                "confidence": est.confidence,
                "photos": len(images),
            },
        )
        match decision:
            case OutOfScope():
                return Reply(render.OUT_OF_SCOPE_TEXT, reply_to)
            case Clarify(topic):
                return Reply(render.CLARIFY_TEXT[topic], reply_to)
            case MealDraft():
                meal = self._save(decision, message, reply_to, user.telegram_id, file_id)
                return self._meal_reply(meal, user, reply_to)

    async def _photos(self, message: Incoming) -> tuple[Sequence[Image], str | None]:
        if not message.photos and not message.documents:
            return (), None
        photos = await fetch(self._deps.files, message, self._settings.photo_max_side_px)
        return photos.images, photos.file_id

    def _save(
        self,
        draft: MealDraft,
        message: Incoming,
        source_message_id: int,
        telegram_id: int,
        file_id: str | None,
    ) -> Meal:
        now = self._now()
        return self._repo.add_meal(
            NewMeal(
                telegram_id=telegram_id,
                chat_id=message.chat_id,
                eaten_at=message.sent_at or now,
                items=draft.items,
                assumptions=draft.assumptions,
                total_kcal=draft.total_kcal,
                protein_g=draft.protein_g,
                carbs_g=draft.carbs_g,
                fat_g=draft.fat_g,
                confidence=draft.confidence,
                photo_file_id=file_id,
                source_message_id=source_message_id,
            ),
            now,
        )

    def _meal_reply(self, meal: Meal, user: User, reply_to: int) -> Reply:
        if meal.status != "pending":
            return Reply(self._text(meal, user, render.SAVED_HEADER), reply_to)
        header = render.pending_header(self._settings.auto_confirm_after_min)
        return Reply(
            self._text(meal, user, header),
            reply_to,
            buttons=render.buttons(meal.id),
            on_sent=lambda message_id: self._repo.set_bot_message(meal.id, message_id),
        )

    def _text(self, meal: Meal, user: User, header: str) -> str:
        tz = ZoneInfo(user.tz)
        day = meal.eaten_at.astimezone(tz).date()
        return render.meal_text(
            meal,
            header=header,
            day_total_kcal=self._repo.day_total_kcal(user.telegram_id, day, tz, plus_meal=meal.id),
            target_kcal=user.daily_target_kcal,
        )

    async def handle_callback(self, callback: Incoming) -> Sequence[Outgoing]:
        parsed = render.parse_callback(callback.callback_data)
        meal = self._repo.meal(parsed[1]) if parsed else None
        if parsed is None or meal is None or callback.message_id is None:
            return [Notice(render.UNKNOWN_BUTTON_TEXT)]
        if meal.bot_message_id != callback.message_id:
            # Buttons on an older copy (a replayed reply) or crafted callback data for another meal.
            log.info("calorie.callback_rejected", extra={"reason": "wrong_message"})
            return [Notice(render.UNKNOWN_BUTTON_TEXT)]
        if callback.user_id != meal.telegram_id:
            log.info("calorie.callback_rejected", extra={"reason": "not_owner"})
            return [Notice(render.NOT_OWNER_TEXT)]
        action = parsed[0]
        if action == render.ACTION_CORRECT:
            # Corrections are replies to the meal's message; the button only says how.
            return [Notice(render.CORRECT_NOTICE)]
        status = _ACTION_STATUS[action]
        if not self._repo.set_status(meal.id, status, expected="pending"):
            current = self._repo.meal(meal.id) or meal
            return self._already_done(callback.message_id, current)
        log.info("calorie.meal_updated", extra={"meal_id": meal.id, "status": status})
        updated = replace(meal, status=status)
        return [
            Notice(render.ACTION_NOTICE[action]),
            self._final_edit(callback.message_id, updated),
        ]

    def _already_done(self, message_id: int, current: Meal) -> Sequence[Outgoing]:
        # Refreshed every time, so buttons left by a failed edit go away on the next press.
        return [Notice(render.ALREADY_DONE_TEXT), self._final_edit(message_id, current)]

    def _final_edit(self, message_id: int, meal: Meal, header: str = render.SAVED_HEADER) -> Edit:
        if meal.status == "deleted":
            return Edit(message_id, render.CANCELLED_TEXT)
        user = self._repo.user(meal.telegram_id)
        if user is None:
            raise LookupError("meal without a user row")
        return Edit(message_id, self._text(meal, user, header))

    def scheduled_jobs(self) -> Sequence[ScheduledJob]:
        jobs = [ScheduledJob("auto_confirm", AUTO_CONFIRM_EVERY, self.auto_confirm)]
        if self._recap_at is not None:
            jobs.append(ScheduledJob("recap", RECAP_EVERY, self.recap))
        return jobs

    async def recap(self) -> Sequence[Outgoing]:
        """The latest due day's recap, once: marked sent only after it reached the chat."""
        if self._recap_at is None:
            return []
        local = self._now().astimezone(ZoneInfo(self._deps.group.tz))
        day = local.date() if local.time() >= self._recap_at else local.date() - timedelta(days=1)
        if not self._repo.any_recap_sent():
            # First run: the group never expected a recap for a day before the bot had one.
            self._repo.mark_recap_sent(day, self._now())
            log.info("calorie.recap_seeded")
            return []
        if self._repo.recap_sent(day):
            return []
        allowed = set(self._deps.group.allowed_users)
        users = [u for u in self._repo.users() if u.telegram_id in allowed]
        if not users:
            return []
        per_user = [
            (u, self._repo.counted_meals(u.telegram_id, day, day, ZoneInfo(u.tz))) for u in users
        ]
        log.info("calorie.recap", extra={"users": len(users)})
        return [
            Reply(
                render.recap_text(day, per_user),
                on_sent=lambda _message_id: self._repo.mark_recap_sent(day, self._now()),
            )
        ]

    def commands(self) -> Sequence[Command]:
        return render.COMMANDS

    async def auto_confirm(self) -> Sequence[Outgoing]:
        cutoff = self._now() - timedelta(minutes=self._settings.auto_confirm_after_min)
        out: list[Outgoing] = []
        # Only this group's chat: edits go there, and meals from a chat it migrated away from
        # point at messages that no longer exist in it.
        for meal in self._repo.stale_pending(cutoff, self._deps.group.chat_id):
            try:
                out.extend(self._settle(meal))
            except Exception:
                # One bad meal must not hold back the others; it is retried on the next tick.
                log.exception("calorie.auto_confirm_failed", extra={"meal_id": meal.id})
        return out

    def _settle(self, meal: Meal) -> Sequence[Outgoing]:
        if meal.bot_message_id is None:
            # Its reply never reached the chat, so the user never saw or kept it.
            if self._repo.set_status(meal.id, "deleted", expected="pending"):
                log.info("calorie.unseen_deleted", extra={"meal_id": meal.id})
            return []
        # Built before confirming: a failure here leaves the meal pending, never saved with buttons.
        edit = self._final_edit(
            meal.bot_message_id, replace(meal, status="confirmed"), render.AUTO_SAVED_HEADER
        )
        if not self._repo.set_status(meal.id, "confirmed", expected="pending"):
            return []  # pressed between the select and now
        log.info("calorie.auto_confirmed", extra={"meal_id": meal.id})
        return [edit]
