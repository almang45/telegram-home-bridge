"""getUpdates long-polling loop with backoff and a heartbeat file for the healthcheck."""

import asyncio
import logging
import random
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from telegram.error import InvalidToken, RetryAfter, TelegramError

from bridge.core.bridge import Bridge
from bridge.core.telegram_api import TelegramAPI
from bridge.storage.core_repo import CoreRepository

log = logging.getLogger(__name__)

POLL_TIMEOUT_S = 25
BACKOFF_BASE_S = 1.0
BACKOFF_MAX_S = 60.0
# Well below the healthcheck's heartbeat threshold (90 s), so any wait reads as alive.
HEARTBEAT_EVERY_S = 10.0
# About 30 s of backoff: a blip stays in the log, an outage becomes one alert after it ends.
OUTAGE_ALERT_AFTER = 5


def backoff(attempt: int, rng: random.Random | None = None) -> float:
    """Exponential backoff with equal jitter: uniform in [cap/2, cap]."""
    cap = min(BACKOFF_MAX_S, BACKOFF_BASE_S * 2**attempt)
    return cap * (0.5 + (rng or random).random() / 2)


def retry_after_seconds(exc: RetryAfter) -> float:
    value = exc.retry_after
    return value.total_seconds() if isinstance(value, timedelta) else float(value)


class Poller:
    def __init__(
        self,
        telegram: TelegramAPI,
        bridge: Bridge,
        repo: CoreRepository,
        heartbeat: Path,
        poll_timeout: int = POLL_TIMEOUT_S,
    ) -> None:
        self._telegram = telegram
        self._alerts = bridge.alerts
        self._bridge = bridge
        self._repo = repo
        self._heartbeat = heartbeat
        self._poll_timeout = poll_timeout

    async def run(self, stop: asyncio.Event) -> None:
        attempt = 0
        down_since = datetime.now(UTC)
        replayed = await self._beating(self._bridge.replay_pending(), stop)
        log.info("poller.started", extra={"offset": self._repo.get_offset(), "replayed": replayed})
        while not stop.is_set():
            delay = 0.0
            try:
                updates = await self._beating(
                    self._telegram.get_updates(self._repo.get_offset(), self._poll_timeout), stop
                )
            except RetryAfter as exc:
                delay = retry_after_seconds(exc)
                log.warning("poller.flood_wait", extra={"delay_s": delay})
            except InvalidToken:
                raise
            except TelegramError as exc:
                delay = backoff(attempt)
                if attempt == 0:
                    down_since = datetime.now(UTC)
                attempt += 1
                log.warning(
                    "poller.error",
                    extra={"error": type(exc).__name__, "attempt": attempt, "delay_s": delay},
                )
                if attempt >= OUTAGE_ALERT_AFTER:
                    # Sent by the flush after the first good poll; repeats only update the count.
                    self._alerts.alert(
                        "telegram.unreachable",
                        f"Telegram API was unreachable from {down_since:%Y-%m-%d %H:%M} UTC "
                        f"({attempt} failed polls); polling works again.",
                    )
            else:
                attempt = 0
                if updates is None:
                    break
                try:
                    await self._beating(self._alerts.flush(), stop)
                except Exception:
                    # A broken admin chat must never stop polling the groups.
                    log.exception("alert.flush_failed")
                if updates:
                    await self._beating(
                        self._bridge.receive(updates, updates[-1].update_id + 1), stop
                    )
            if delay:
                # Beats while waiting: a flood wait can outlast the healthcheck threshold.
                await self._beating(_pause(delay), stop)
        log.info("poller.stopped")

    async def _beating[T](self, coro: Coroutine[Any, Any, T], stop: asyncio.Event) -> T | None:
        """Await coro with a fresh heartbeat throughout; cancel it and return None on stop.

        Long polls, flood waits and queue backpressure are all waiting, not hanging.
        """
        task = asyncio.ensure_future(coro)
        stopper = asyncio.ensure_future(stop.wait())
        try:
            while not task.done() and not stop.is_set():
                self._beat()
                await asyncio.wait(
                    {task, stopper}, timeout=HEARTBEAT_EVERY_S, return_when=asyncio.FIRST_COMPLETED
                )
        finally:
            stopper.cancel()
            if not task.done():
                task.cancel()
                # Telegram confirms only through the next offset and stashed updates replay,
                # so a cancelled poll or intake loses nothing.
                await asyncio.gather(task, return_exceptions=True)
        return None if task.cancelled() else task.result()

    def _beat(self) -> None:
        try:
            self._heartbeat.touch()
        except OSError as exc:
            # Not fatal for message handling; the healthcheck will report it.
            log.error("heartbeat.write_failed", extra={"error": exc.strerror})


async def _pause(delay: float) -> None:
    await asyncio.sleep(delay)
