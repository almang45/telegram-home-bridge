"""Spend guards: per-user token bucket and a persisted daily model-call cap per group."""

import time
from collections.abc import Callable, Sequence
from datetime import datetime
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from bridge.core.config import Group
from bridge.core.model import Image, ModelClient
from bridge.storage.core_repo import CoreRepository


class DailyLimitError(Exception):
    """The group used its model calls for today; resets at local midnight.

    Not a ModelError on purpose: a handler catching ModelError must not swallow the cap.
    """

    def __init__(self, day: str, cap: int) -> None:
        super().__init__(f"daily model call cap {cap} reached for {day}")
        self.day = day
        self.cap = cap


class TokenBucket:
    def __init__(
        self, capacity: int, per_minute: float, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._capacity = float(capacity)
        self._rate = per_minute / 60
        self._clock = clock
        self._tokens = float(capacity)
        self._last = clock()

    def take(self) -> bool:
        now = self._clock()
        self._tokens = min(self._capacity, self._tokens + (now - self._last) * self._rate)
        self._last = now
        if self._tokens >= 1:
            self._tokens -= 1
            return True
        return False


class Throttle:
    """Flags only the first rejection after allowed calls: reply once, then stay quiet."""

    def __init__(self) -> None:
        self._notified: set[object] = set()

    def first_rejection(self, key: object, allowed: bool) -> bool:
        if allowed:
            self._notified.discard(key)
            return False
        if key in self._notified:
            return False
        self._notified.add(key)
        return True


class UserRateLimiter:
    def __init__(self, capacity: int, per_minute: float, clock: Callable[[], float]) -> None:
        self._capacity = capacity
        self._per_minute = per_minute
        self._clock = clock
        self._buckets: dict[tuple[int, int], TokenBucket] = {}

    def allow(self, chat_id: int, user_id: int) -> bool:
        key = (chat_id, user_id)
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = self._buckets[key] = TokenBucket(self._capacity, self._per_minute, self._clock)
        return bucket.take()


class LimitedModelClient:
    """ModelClient for one group that refuses calls past the daily cap before reaching the API."""

    def __init__(
        self,
        inner: ModelClient,
        group: Group,
        cap: int,
        repo: CoreRepository,
        now: Callable[[ZoneInfo], datetime] = datetime.now,
    ) -> None:
        self._inner = inner
        self._group = group
        self._cap = cap
        self._repo = repo
        self._now = now

    def _today(self) -> str:
        return self._now(ZoneInfo(self._group.tz)).date().isoformat()

    async def complete[T: BaseModel](
        self,
        schema: type[T],
        *,
        model: str,
        system: str,
        prompt: str,
        images: Sequence[Image] = (),
    ) -> T:
        today = self._today()
        if self._repo.model_calls(self._group.name, today) >= self._cap:
            raise DailyLimitError(today, self._cap)
        # Counted before the call: a failed or retried request still costs quota.
        self._repo.add_model_call(self._group.name, today)
        return await self._inner.complete(
            schema, model=model, system=system, prompt=prompt, images=images
        )
