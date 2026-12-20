"""getUpdates long-polling loop with backoff and a heartbeat file for the healthcheck."""

import asyncio
import logging
import random
from collections.abc import Coroutine
from datetime import timedelta
from pathlib import Path
from typing import Any

from telegram.error import InvalidToken, RetryAfter, TelegramError

from bridge.core.bridge import Bridge
from bridge.core.telegram_api import TelegramAPI
from bridge.storage.core_repo import CoreRepository

log = logging.getLogger(__name__)

POLL_TIMEOUT_S = 25
BACKOFF_BASE_S = 1.0
# Below the healthcheck's heartbeat threshold, so backing off alone never reads as stuck.
BACKOFF_MAX_S = 60.0


def backoff(attempt: int, rng: random.Random | None = None) -> float:
    """Exponential backoff with full jitter in [cap/2, cap]."""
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
        self._bridge = bridge
        self._repo = repo
        self._heartbeat = heartbeat
        self._poll_timeout = poll_timeout

    async def run(self, stop: asyncio.Event) -> None:
        attempt = 0
        log.info("poller.started", extra={"offset": self._repo.get_offset()})
        while not stop.is_set():
            self._beat()
            delay = 0.0
            try:
                updates = await _unless_stopped(
                    self._telegram.get_updates(self._repo.get_offset(), self._poll_timeout), stop
                )
            except RetryAfter as exc:
                delay = retry_after_seconds(exc)
                log.warning("poller.flood_wait", extra={"delay_s": delay})
            except InvalidToken:
                raise
            except TelegramError as exc:
                delay = backoff(attempt)
                attempt += 1
                log.warning(
                    "poller.error",
                    extra={"error": type(exc).__name__, "attempt": attempt, "delay_s": delay},
                )
            else:
                attempt = 0
                if updates is None:
                    break
                if updates:
                    await self._bridge.receive(updates, updates[-1].update_id + 1)
            if delay:
                await _sleep_unless_stopped(delay, stop)
        log.info("poller.stopped")

    def _beat(self) -> None:
        try:
            self._heartbeat.touch()
        except OSError as exc:
            # Not fatal for message handling; the healthcheck will report it.
            log.error("heartbeat.write_failed", extra={"error": exc.strerror})


async def _unless_stopped[T](coro: Coroutine[Any, Any, T], stop: asyncio.Event) -> T | None:
    """Await coro, or cancel it when stop is set so SIGTERM does not wait out a long poll."""
    task = asyncio.ensure_future(coro)
    stopper = asyncio.ensure_future(stop.wait())
    try:
        await asyncio.wait({task, stopper}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stopper.cancel()
    if task.done():
        return task.result()
    task.cancel()
    # Telegram only confirms updates through the next offset, so a cancelled poll loses nothing.
    await asyncio.gather(task, return_exceptions=True)
    return None


async def _sleep_unless_stopped(delay: float, stop: asyncio.Event) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=delay)
    except TimeoutError:
        return
