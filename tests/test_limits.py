from collections.abc import Callable, Sequence
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from pydantic import BaseModel

from bridge.core.config import Group
from bridge.core.limits import DailyLimitError, LimitedModelClient, Throttle, TokenBucket
from bridge.core.model import Image
from bridge.storage.core_repo import CoreRepository


class Answer(BaseModel):
    text: str


class CountingModel:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def complete[T: BaseModel](
        self, schema: type[T], *, model: str, system: str, prompt: str, images: Sequence[Image] = ()
    ) -> T:
        self.calls.append(prompt)
        return schema.model_validate({"text": f"model:{prompt}"})


def fixed_now(value: datetime) -> Callable[[ZoneInfo], datetime]:
    return lambda tz: value.replace(tzinfo=tz)


def test_token_bucket_refills() -> None:
    now = [0.0]
    bucket = TokenBucket(2, per_minute=60, clock=lambda: now[0])
    assert [bucket.take() for _ in range(3)] == [True, True, False]
    now[0] += 1
    assert bucket.take()
    assert not bucket.take()


def test_throttle_reports_first_rejection_until_allowed() -> None:
    t = Throttle()
    assert [t.first_rejection("k", False) for _ in range(2)] == [True, False]
    assert not t.first_rejection("k", True)
    assert t.first_rejection("k", False)


async def test_daily_cap_blocks_until_next_day_and_survives_restart(
    core_repo: CoreRepository,
) -> None:
    grp = Group.model_construct(name="a", chat_id=-1, tz="Asia/Jakarta")
    inner = CountingModel()
    day1 = fixed_now(datetime(2026, 12, 20, 23, 0))

    async def ask(client: LimitedModelClient, prompt: str) -> str:
        return (await client.complete(Answer, model="m", system="s", prompt=prompt)).text

    client = LimitedModelClient(inner, grp, 2, core_repo, now=day1)
    assert await ask(client, "1") == "model:1"
    assert await ask(client, "2") == "model:2"
    with pytest.raises(DailyLimitError) as exc:
        await ask(client, "3")
    assert exc.value.day == "2026-12-20"

    restarted = LimitedModelClient(inner, grp, 2, core_repo, now=day1)
    with pytest.raises(DailyLimitError):
        await ask(restarted, "4")
    assert inner.calls == ["1", "2"]

    day2 = LimitedModelClient(inner, grp, 2, core_repo, now=fixed_now(datetime(2026, 12, 21, 0, 1)))
    assert await ask(day2, "5") == "model:5"
    assert inner.calls == ["1", "2", "5"]
