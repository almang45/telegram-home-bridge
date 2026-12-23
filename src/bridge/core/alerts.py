"""Operator alerts to the admin chat: deduplicated per key, rate limited, sent when Telegram works.

Alert texts name groups, handlers and counts only: never message text, captions, photos, model
output, tokens or user and chat ids.
"""

import logging
import time
from collections import deque
from collections.abc import Callable

from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError

from bridge.core.telegram_api import TelegramAPI
from bridge.core.updates import Reply

log = logging.getLogger(__name__)

# One alert per key per hour: a condition that persists is reported once, not per occurrence.
COOLDOWN_S = 3600.0
# Across all keys, so a cascade of different failures cannot flood the admin chat either.
MAX_PER_HOUR = 10
_HOUR_S = 3600.0


class Alerter:
    """Collects alerts; the poller sends them after a successful poll, so none is lost offline.

    Raising never blocks or fails the caller: an alert raised while Telegram is unreachable
    waits, and repeats of it only update its text.
    """

    def __init__(
        self,
        telegram: TelegramAPI,
        chat_id: int | None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._telegram = telegram
        self._chat_id = chat_id
        self._clock = clock
        self._pending: dict[str, str] = {}
        self._sent_at: dict[str, float] = {}
        self._sent: deque[float] = deque()
        self._hits: dict[str, deque[float]] = {}
        self._rate_limited = False

    @property
    def enabled(self) -> bool:
        return self._chat_id is not None

    def alert(self, key: str, text: str, *, times: int = 1, within_s: float = 0.0) -> None:
        """Queue `text` under `key`, once `key` was raised `times` times within `within_s`."""
        if self._chat_id is None:
            return
        now = self._clock()
        if times > 1:
            hits = self._hits.setdefault(key, deque())
            hits.append(now)
            while now - hits[0] > within_s:
                hits.popleft()
            if len(hits) < times:
                return
        sent = self._sent_at.get(key)
        if sent is not None and now - sent < COOLDOWN_S:
            log.info("alert.suppressed", extra={"alert": key})
            return
        if key not in self._pending:
            log.info("alert.raised", extra={"alert": key})
        self._pending[key] = text

    async def flush(self) -> None:
        """Send pending alerts, oldest first.

        A transient failure stops the flush and retries next time; a permanent one (bot blocked or
        removed, chat not found) drops that alert, or it would hold back every other one forever.
        """
        if self._chat_id is None:
            return
        for key, text in list(self._pending.items()):
            now = self._clock()
            while self._sent and now - self._sent[0] > _HOUR_S:
                self._sent.popleft()
            if len(self._sent) >= MAX_PER_HOUR:
                if not self._rate_limited:
                    log.warning("alert.rate_limited", extra={"pending": len(self._pending)})
                    self._rate_limited = True
                return
            self._rate_limited = False
            try:
                await self._telegram.send(self._chat_id, None, Reply(text))
            except TelegramError as exc:
                # BadRequest is a NetworkError subclass in PTB, but retrying it cannot help.
                if isinstance(exc, NetworkError | RetryAfter) and not isinstance(exc, BadRequest):
                    log.warning(
                        "alert.send_failed", extra={"alert": key, "error": type(exc).__name__}
                    )
                    return
                log.error("alert.dropped", extra={"alert": key, "error": type(exc).__name__})
                del self._pending[key]
                # The cooldown also applies, so a broken admin chat logs once per key per hour.
                self._sent_at[key] = now
                continue
            del self._pending[key]
            self._sent_at[key] = now
            self._sent.append(now)
            self._hits.pop(key, None)
            log.info("alert.sent", extra={"alert": key})
