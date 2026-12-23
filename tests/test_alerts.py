import pytest
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut

from bridge.core import alerts as alerts_mod
from bridge.core.alerts import Alerter
from tests.fakes import FakeTelegram

ADMIN = -4242


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _alerter() -> tuple[Alerter, FakeTelegram, Clock]:
    tg, clock = FakeTelegram(), Clock()
    return Alerter(tg, ADMIN, clock), tg, clock


async def test_disabled_without_admin_chat() -> None:
    tg = FakeTelegram()
    alerter = Alerter(tg, None)
    alerter.alert("k", "text")
    await alerter.flush()
    assert not alerter.enabled
    assert tg.sent == []


async def test_same_key_is_sent_once_per_cooldown() -> None:
    alerter, tg, clock = _alerter()
    for _ in range(3):
        alerter.alert("k", "text")
        await alerter.flush()
    clock.now += alerts_mod.COOLDOWN_S - 1
    alerter.alert("k", "text")
    await alerter.flush()
    assert tg.sent == [(ADMIN, None, "text")]
    clock.now += 1
    alerter.alert("k", "again")
    await alerter.flush()
    assert tg.texts(ADMIN) == ["text", "again"]


async def test_failed_send_keeps_the_latest_text_for_the_next_flush() -> None:
    alerter, tg, _ = _alerter()
    tg.send_errors = [NetworkError("down"), NetworkError("down")]
    for n in (1, 2, 3):
        alerter.alert("k", f"attempt {n}")
        await alerter.flush()
    assert tg.texts(ADMIN) == ["attempt 3"]


@pytest.mark.parametrize(
    "error", [NetworkError("down"), TimedOut(), RetryAfter(5)], ids=lambda e: type(e).__name__
)
async def test_transient_errors_are_retried(error: Exception) -> None:
    alerter, tg, _ = _alerter()
    tg.send_errors = [error]
    alerter.alert("k", "text")
    await alerter.flush()
    await alerter.flush()
    assert tg.texts(ADMIN) == ["text"]


@pytest.mark.parametrize(
    "error",
    [Forbidden("bot was blocked by the user"), BadRequest("Chat not found")],
    ids=lambda e: type(e).__name__,
)
async def test_permanent_errors_drop_the_alert_and_let_the_others_through(
    error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    alerter, tg, _ = _alerter()
    tg.send_errors = [error]
    alerter.alert("bad", "first")
    alerter.alert("good", "second")
    await alerter.flush()
    assert tg.texts(ADMIN) == ["second"]
    alerter.alert("bad", "first")  # inside the cooldown: not retried, not logged again
    await alerter.flush()
    assert tg.texts(ADMIN) == ["second"]
    assert [r.getMessage() for r in caplog.records].count("alert.dropped") == 1


async def test_threshold_counts_only_hits_inside_the_window() -> None:
    alerter, tg, clock = _alerter()
    for _ in range(2):
        alerter.alert("k", "x", times=3, within_s=60)
        clock.now += 40
    alerter.alert("k", "x", times=3, within_s=60)  # the first hit is now 80 s old
    await alerter.flush()
    assert tg.sent == []
    alerter.alert("k", "x", times=3, within_s=60)
    await alerter.flush()
    assert tg.texts(ADMIN) == ["x"]


async def test_global_rate_limit_holds_alerts_back(caplog: pytest.LogCaptureFixture) -> None:
    alerter, tg, clock = _alerter()
    for i in range(alerts_mod.MAX_PER_HOUR + 2):
        alerter.alert(f"k{i}", f"t{i}")
    await alerter.flush()
    await alerter.flush()
    assert len(tg.sent) == alerts_mod.MAX_PER_HOUR
    assert [r.getMessage() for r in caplog.records].count("alert.rate_limited") == 1
    clock.now += 3601
    await alerter.flush()
    assert len(tg.sent) == alerts_mod.MAX_PER_HOUR + 2
