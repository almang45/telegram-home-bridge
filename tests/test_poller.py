import asyncio
import random
from datetime import timedelta
from pathlib import Path

import pytest
from telegram.error import InvalidToken, NetworkError, RetryAfter, TimedOut

from bridge.core import bridge as bridge_mod
from bridge.core import poller as poller_mod
from bridge.core.bridge import Bridge
from bridge.core.poller import Poller, backoff, retry_after_seconds
from bridge.core.router import Router
from bridge.storage.core_repo import CoreRepository
from tests.fakes import (
    GROUP_A,
    GROUP_B,
    REGISTRY,
    FakeModelClient,
    FakeTelegram,
    group,
    make_config,
    make_update,
)


def _poller(
    tmp_path: Path, repo: CoreRepository, tg: FakeTelegram, groups: list[dict[str, object]]
) -> tuple[Poller, Bridge]:
    config = make_config(tmp_path, groups)
    router = Router.build(config, REGISTRY, FakeModelClient(), repo, tmp_path, files=tg)
    bridge = Bridge(tg, router, repo, config)
    return Poller(tg, bridge, repo, tmp_path / "hb", poll_timeout=1), bridge


async def _run(poller: Poller, bridge: Bridge, tg: FakeTelegram, replies: int) -> None:
    stop = asyncio.Event()
    task = asyncio.create_task(poller.run(stop))
    for _ in range(400):
        if len(tg.sent) >= replies:
            break
        await asyncio.sleep(0.005)
    stop.set()
    await asyncio.wait_for(task, timeout=2)
    await bridge.drain(1)


async def test_backlog_from_downtime_is_processed_in_order(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    # More than user_burst (5) and queue_size (20): none may be dropped.
    count = 30
    tg = FakeTelegram(
        [make_update(i, text=f"m{i}", date=1_700_000_000) for i in range(1, count + 1)]
    )
    poller, bridge = _poller(tmp_path, core_repo, tg, [group("a", GROUP_A)])
    await _run(poller, bridge, tg, replies=count)
    assert tg.texts() == [f"m{i}" for i in range(1, count + 1)]
    assert core_repo.get_offset() == count + 1
    assert tg.offsets[0] is None


async def test_offset_restored_from_db(tmp_path: Path, core_repo: CoreRepository) -> None:
    core_repo.set_offset(10)
    tg = FakeTelegram([make_update(9, text="old"), make_update(10, text="new")])
    poller, bridge = _poller(tmp_path, core_repo, tg, [group("a", GROUP_A)])
    await _run(poller, bridge, tg, replies=1)
    assert tg.offsets[0] == 10
    assert tg.texts() == ["new"]


async def test_handler_exception_does_not_stop_polling(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    tg = FakeTelegram(
        [make_update(1, chat_id=GROUP_B, text="x"), make_update(2, chat_id=GROUP_A, text="ok")]
    )
    poller, bridge = _poller(
        tmp_path, core_repo, tg, [group("a", GROUP_A), group("b", GROUP_B, "boom")]
    )
    await _run(poller, bridge, tg, replies=2)
    assert sorted(tg.texts()) == sorted([bridge_mod.FAILED_TEXT, "ok"])


async def test_network_errors_back_off_and_recover(
    tmp_path: Path, core_repo: CoreRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    delays: list[float] = []

    async def no_sleep(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(poller_mod, "_pause", no_sleep)
    tg = FakeTelegram([make_update(1, text="after")])
    tg.errors = [NetworkError("down"), TimedOut(), RetryAfter(7)]
    poller, bridge = _poller(tmp_path, core_repo, tg, [group("a", GROUP_A)])
    await _run(poller, bridge, tg, replies=1)
    assert tg.texts() == ["after"]
    assert 0.5 <= delays[0] <= 1
    assert 1 <= delays[1] <= 2
    assert delays[2] == 7


async def test_invalid_token_is_fatal(tmp_path: Path, core_repo: CoreRepository) -> None:
    tg = FakeTelegram()
    tg.errors = [InvalidToken("Unauthorized")]
    poller, _ = _poller(tmp_path, core_repo, tg, [group("a", GROUP_A)])
    with pytest.raises(InvalidToken):
        await poller.run(asyncio.Event())


async def test_stop_cancels_long_poll_and_writes_heartbeat(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    tg = FakeTelegram()
    tg.block = True
    poller, _ = _poller(tmp_path, core_repo, tg, [group("a", GROUP_A)])
    stop = asyncio.Event()
    task = asyncio.create_task(poller.run(stop))
    for _ in range(100):
        if tg.offsets:
            break
        await asyncio.sleep(0.005)
    assert (tmp_path / "hb").exists()
    stop.set()
    await asyncio.wait_for(task, timeout=1)


async def test_heartbeat_stays_fresh_while_intake_waits_for_queue_room(
    tmp_path: Path, core_repo: CoreRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(poller_mod, "HEARTBEAT_EVERY_S", 0.01)
    tg = FakeTelegram([make_update(i, text=f"m{i}") for i in range(1, 4)])
    config = make_config(tmp_path, [group("a", GROUP_A, "gate")], limits={"queue_size": 1})
    router = Router.build(config, REGISTRY, FakeModelClient(), core_repo, tmp_path, files=tg)
    bridge = Bridge(tg, router, core_repo, config)
    hb = tmp_path / "hb"
    poller = Poller(tg, bridge, core_repo, hb, poll_timeout=1)
    stop = asyncio.Event()
    task = asyncio.create_task(poller.run(stop))
    await asyncio.sleep(0.05)
    first = hb.stat().st_mtime_ns
    await asyncio.sleep(0.05)
    assert hb.stat().st_mtime_ns > first  # intake is blocked on m3, yet the heartbeat moves
    assert tg.sent == []
    stop.set()
    await asyncio.wait_for(task, timeout=1)
    await bridge.drain(0.01)
    assert [uid for uid, _ in core_repo.pending()] == [1, 2, 3]


async def test_heartbeat_failure_is_logged(
    tmp_path: Path, core_repo: CoreRepository, caplog: pytest.LogCaptureFixture
) -> None:
    tg = FakeTelegram()
    config = make_config(tmp_path, [group("a", GROUP_A)])
    bridge = Bridge(
        tg,
        Router.build(config, REGISTRY, FakeModelClient(), core_repo, tmp_path, files=tg),
        core_repo,
        config,
    )
    poller = Poller(tg, bridge, core_repo, tmp_path / "missing" / "hb", poll_timeout=1)
    stop = asyncio.Event()
    task = asyncio.create_task(poller.run(stop))
    await asyncio.sleep(0.02)
    stop.set()
    await asyncio.wait_for(task, timeout=1)
    assert any(r.getMessage() == "heartbeat.write_failed" for r in caplog.records)


async def test_flood_wait_keeps_heartbeat_fresh_and_stops_early(
    tmp_path: Path, core_repo: CoreRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(poller_mod, "HEARTBEAT_EVERY_S", 0.01)
    tg = FakeTelegram()
    tg.errors = [RetryAfter(timedelta(hours=1))]  # far beyond the 90 s heartbeat threshold
    poller, _ = _poller(tmp_path, core_repo, tg, [group("a", GROUP_A)])
    hb = tmp_path / "hb"
    stop = asyncio.Event()
    task = asyncio.create_task(poller.run(stop))
    await asyncio.sleep(0.05)
    first = hb.stat().st_mtime_ns
    await asyncio.sleep(0.05)
    assert hb.stat().st_mtime_ns > first
    assert tg.offsets == [None]  # still waiting out the flood wait
    stop.set()
    await asyncio.wait_for(task, timeout=1)


def test_backoff_is_capped_with_jitter() -> None:
    rng = random.Random(1)
    values = [backoff(n, rng) for n in range(12)]
    assert all(v <= poller_mod.BACKOFF_MAX_S for v in values)
    assert values[-1] >= poller_mod.BACKOFF_MAX_S / 2
    assert len(set(values)) == len(values)


def test_retry_after_accepts_int_and_timedelta() -> None:
    assert retry_after_seconds(RetryAfter(3)) == 3
    assert retry_after_seconds(RetryAfter(timedelta(seconds=2))) == 2


async def test_minutes_of_network_outage_make_one_admin_alert(
    tmp_path: Path, core_repo: CoreRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = -4242
    clock = [0.0]

    async def fake_sleep(delay: float) -> None:
        clock[0] += delay

    monkeypatch.setattr(poller_mod, "_pause", fake_sleep)
    tg = FakeTelegram([make_update(1, text="after")])
    # Twelve failed polls: 3.5 to 7 minutes of jittered backoff on the fake clock.
    tg.errors = [NetworkError("down")] * 12
    config = make_config(tmp_path, [group("a", GROUP_A)], admin_chat_id=admin)
    router = Router.build(config, REGISTRY, FakeModelClient(), core_repo, tmp_path, files=tg)
    bridge = Bridge(tg, router, core_repo, config, lambda: clock[0])
    poller = Poller(tg, bridge, core_repo, tmp_path / "hb", poll_timeout=1)
    await _run(poller, bridge, tg, replies=2)

    assert clock[0] > 3 * 60
    alerts = tg.texts(admin)
    assert len(alerts) == 1
    assert "unreachable" in alerts[0]
    assert "12 failed polls" in alerts[0]
    assert tg.texts(GROUP_A) == ["after"]

    # A second outage within the hour is logged, not alerted again.
    tg.errors = [NetworkError("down")] * 6
    tg.server = [make_update(2, text="again")]
    await _run(poller, bridge, tg, replies=3)
    assert tg.texts(admin) == alerts


async def test_failing_alert_flush_does_not_stop_polling(
    tmp_path: Path,
    core_repo: CoreRepository,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tg = FakeTelegram([make_update(1, text="ok")])
    poller, bridge = _poller(tmp_path, core_repo, tg, [group("a", GROUP_A)])

    async def broken_flush() -> None:
        raise RuntimeError("alerter bug")

    monkeypatch.setattr(bridge.alerts, "flush", broken_flush)
    await _run(poller, bridge, tg, replies=1)
    assert tg.texts(GROUP_A) == ["ok"]
    assert "alert.flush_failed" in caplog.messages
