import asyncio
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from telegram import Update
from telegram.error import BadRequest, Forbidden, TimedOut

from bridge.core import bridge as bridge_mod
from bridge.core.bridge import Bridge
from bridge.core.router import Router
from bridge.core.updates import Edit, Notice, Outgoing, Reply
from bridge.handlers.base import ScheduledJob
from bridge.storage.core_repo import CoreRepository
from tests.fakes import (
    ALICE,
    BOB,
    GROUP_A,
    GROUP_B,
    FakeModelClient,
    FakeTelegram,
    GateHandler,
    OutgoingHandler,
    callback_update,
    group,
    make_config,
    make_update,
)
from tests.fakes import REGISTRY as TEST_REGISTRY


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@dataclass
class Env:
    bridge: Bridge
    tg: FakeTelegram
    model: FakeModelClient
    router: Router
    clock: Clock

    async def feed(self, *updates: Any) -> None:
        await self.bridge.receive(list(updates), updates[-1].update_id + 1)
        await asyncio.wait_for(self.bridge.join(), timeout=2)


def build(
    tmp_path: Path,
    repo: CoreRepository,
    groups: list[dict[str, Any]],
    timeout_s: float | None = None,
    **top: Any,
) -> Env:
    config = make_config(tmp_path, groups, **top)
    if timeout_s is not None:
        # Below the model budget on purpose; model_copy skips the validator that forbids it.
        limits = config.limits.model_copy(update={"message_timeout_s": timeout_s})
        config = config.model_copy(update={"limits": limits})
    model = FakeModelClient()
    tg = FakeTelegram()
    router = Router.build(config, TEST_REGISTRY, model, repo, tmp_path, files=tg)
    clock = Clock()
    return Env(Bridge(tg, router, repo, config, clock), tg, model, router, clock)


def gate(env: Env, chat_id: int, thread_id: int | None = None) -> GateHandler:
    route = env.router.resolve(chat_id, thread_id)
    assert route is not None
    assert isinstance(route.handler, GateHandler)
    return route.handler


async def test_echo_end_to_end(tmp_path: Path, core_repo: CoreRepository) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A)])
    await env.feed(make_update(1, text="hello"))
    assert env.tg.sent == [(GROUP_A, None, "hello")]
    assert core_repo.is_processed(1)
    assert core_repo.pending() == []
    assert core_repo.get_offset() == 2


async def test_groups_with_different_handlers_are_isolated(
    tmp_path: Path, core_repo: CoreRepository, caplog: pytest.LogCaptureFixture
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A), group("b", GROUP_B, "boom")])
    await env.feed(
        make_update(1, chat_id=GROUP_B, text="x"),
        make_update(2, chat_id=GROUP_A, text="a1"),
        make_update(3, chat_id=GROUP_B, text="y"),
        make_update(4, chat_id=GROUP_A, text="a2"),
    )
    assert env.tg.texts(GROUP_A) == ["a1", "a2"]
    assert env.tg.texts(GROUP_B) == [bridge_mod.FAILED_TEXT] * 2
    failures = [r for r in caplog.records if r.getMessage() == "handler.failed"]
    assert len(failures) == 2
    assert failures[0].exc_info is not None
    assert all(core_repo.is_processed(i) for i in range(1, 5))


async def test_topic_routes_to_its_own_handler(tmp_path: Path, core_repo: CoreRepository) -> None:
    env = build(
        tmp_path,
        core_repo,
        [group("chat", GROUP_A, "echo"), group("topic", GROUP_A, "boom", thread_id=7)],
    )
    await env.feed(make_update(1, thread_id=7, text="t"), make_update(2, thread_id=8, text="other"))
    assert env.tg.sent == [
        (GROUP_A, 7, bridge_mod.FAILED_TEXT),
        (GROUP_A, 8, "other"),
    ]


async def test_callback_is_answered_and_routed(tmp_path: Path, core_repo: CoreRepository) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A)])
    await env.feed(callback_update(1))
    assert env.tg.answered == ["cb1"]
    assert env.tg.texts() == ["callback: yes"]


async def test_unsupported_update_is_completed(tmp_path: Path, core_repo: CoreRepository) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A)])
    post = {"message_id": 1, "date": 1, "chat": {"id": -7, "type": "channel"}, "text": "x"}
    poll = Update.de_json({"update_id": 1, "channel_post": post}, None)
    await env.feed(poll)
    assert core_repo.is_processed(1)
    assert env.tg.sent == []


# --- allowlist (#11) ---


async def test_unknown_chat_is_dropped_and_bot_leaves(
    tmp_path: Path, core_repo: CoreRepository, caplog: pytest.LogCaptureFixture
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "model")])
    await env.feed(make_update(1, chat_id=-999, new_member=12345, text=None))
    await env.feed(make_update(2, chat_id=-999, text="hello"))
    assert env.model.calls == []
    assert env.tg.sent == []
    assert env.tg.left == [-999, -999]
    rejected = [r for r in caplog.records if r.getMessage() == "update.rejected"]
    assert rejected[0].levelno == logging.WARNING
    assert core_repo.is_processed(1)


async def test_unknown_user_is_dropped_silently(
    tmp_path: Path, core_repo: CoreRepository, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "model")])
    await env.feed(make_update(1, user_id=BOB, text="secret words"))
    assert env.model.calls == []
    assert env.tg.sent == []
    assert env.tg.left == []
    record = next(r for r in caplog.records if r.getMessage() == "update.rejected")
    assert record.levelno == logging.WARNING
    assert record.reason == "unknown_user"  # type: ignore[attr-defined]
    assert "secret words" not in caplog.text


async def test_unroutable_topic_in_known_chat_does_not_leave(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(tmp_path, core_repo, [group("t", GROUP_A, "model", thread_id=7)])
    await env.feed(make_update(1, thread_id=8))
    assert env.tg.left == []
    assert env.model.calls == []


async def test_rejected_callbacks_are_still_answered(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(
        tmp_path,
        core_repo,
        [group("a", GROUP_A, "model")],
        limits={"user_burst": 1, "user_per_minute": 1},
    )
    await env.feed(
        callback_update(1, user_id=BOB),  # unknown user
        callback_update(2, chat_id=-999),  # unknown chat
        callback_update(3),  # allowed, takes the only token
        callback_update(4),  # rate limited
    )
    assert sorted(env.tg.answered) == ["cb1", "cb2", "cb3", "cb4"]
    assert env.model.calls == []


NEW_SUPERGROUP = -1009


def _from_group(update_id: int) -> Update:
    service = {"migrate_from_chat_id": GROUP_A}
    return make_update(update_id, chat_id=NEW_SUPERGROUP, text=None, service=service)


async def test_group_to_supergroup_migration_never_leaves(
    tmp_path: Path, core_repo: CoreRepository, caplog: pytest.LogCaptureFixture
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "model")])
    await env.feed(
        make_update(
            1, chat_type="group", text=None, service={"migrate_to_chat_id": NEW_SUPERGROUP}
        ),
        _from_group(2),
        make_update(3, chat_id=NEW_SUPERGROUP, text="after"),
    )
    assert env.tg.left == []
    assert env.tg.sent == []
    assert env.model.calls == []
    migrated = [r for r in caplog.records if r.getMessage() == "chat.migrated"]
    assert len(migrated) == 2
    assert all(r.levelno == logging.WARNING for r in migrated)
    assert {(r.old_chat_id, r.new_chat_id) for r in migrated} == {  # type: ignore[attr-defined]
        (GROUP_A, NEW_SUPERGROUP)
    }
    assert "groups.yaml" in migrated[0].action  # type: ignore[attr-defined]
    assert all(core_repo.is_processed(i) for i in (1, 2, 3))


async def test_migrated_supergroup_is_not_left_after_restart(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "model")])
    await env.feed(_from_group(1))
    restarted = build(tmp_path, core_repo, [group("a", GROUP_A, "model")])
    await restarted.feed(make_update(2, chat_id=NEW_SUPERGROUP, text="after restart"))
    assert restarted.tg.left == []
    assert restarted.tg.sent == []
    assert restarted.model.calls == []


async def test_migrated_supergroup_routes_once_configured(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(tmp_path, core_repo, [group("a", NEW_SUPERGROUP, "model")])
    await env.feed(
        _from_group(1),
        make_update(2, chat_id=NEW_SUPERGROUP, text="after"),
    )
    assert env.tg.left == []
    assert env.tg.texts() == ["model:after"]


async def test_migration_of_unknown_group_is_not_adopted(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A)])
    await env.feed(
        make_update(1, chat_id=-77, text=None, service={"migrate_from_chat_id": -76}),
        make_update(2, chat_id=-77, text="hi"),
    )
    assert env.tg.left == [-77]  # left on the ordinary message, not on the migration


@pytest.mark.parametrize(("admins", "expected"), [([], []), ([ALICE], ["model:hi"])])
async def test_private_chat_requires_admin(
    tmp_path: Path, core_repo: CoreRepository, admins: list[int], expected: list[str]
) -> None:
    env = build(tmp_path, core_repo, [group("dm", ALICE, "model")], admin_user_ids=admins)
    await env.feed(make_update(1, chat_id=ALICE, chat_type="private"))
    assert env.tg.texts() == expected
    assert len(env.model.calls) == len(expected)
    assert env.tg.left == []


# --- queues and limits (#12) ---


async def test_same_chat_is_serial_in_send_order(tmp_path: Path, core_repo: CoreRepository) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "gate")])
    handler = gate(env, GROUP_A)
    handler.delays = {"": 0.0}
    first, second = make_update(1, photo=True, text=None), make_update(2, photo=True, text=None)
    handler.delays = {}
    handler.release.set()
    await env.feed(first, second)
    assert env.tg.sent == [(GROUP_A, None, "photo received")] * 2
    assert handler.started == [None, None]


async def test_slow_first_photo_still_answered_first(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "gate")])
    handler = gate(env, GROUP_A)
    handler.delays = {"slow": 0.05, "fast": 0.0}
    await env.feed(make_update(1, text="slow"), make_update(2, text="fast"))
    assert env.tg.texts() == ["slow", "fast"]


async def test_groups_run_in_parallel(tmp_path: Path, core_repo: CoreRepository) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "gate"), group("b", GROUP_B)])
    await env.bridge.receive(
        [make_update(1, text="blocked"), make_update(2, chat_id=GROUP_B, text="b")], 3
    )
    for _ in range(20):
        await asyncio.sleep(0)
    assert env.tg.texts() == ["b"]
    gate(env, GROUP_A).release.set()
    await env.bridge.join()
    assert env.tg.texts() == ["b", "blocked"]


async def test_timeout_cancels_and_replies(tmp_path: Path, core_repo: CoreRepository) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "gate")], timeout_s=0.02)
    gate(env, GROUP_A).delays = {"ok": 0.0}
    await env.feed(make_update(1, text="stuck"), make_update(2, text="ok"))
    assert env.tg.texts() == [bridge_mod.TIMEOUT_TEXT, "ok"]
    assert core_repo.is_processed(1)


async def test_full_queue_holds_back_intake_instead_of_dropping(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "gate")], limits={"queue_size": 1})
    intake = asyncio.create_task(
        env.bridge.receive([make_update(i, text=f"m{i}") for i in range(1, 4)], 4)
    )
    for _ in range(20):
        await asyncio.sleep(0)
    assert not intake.done()  # m1 in the handler, m2 queued, m3 waits for room
    assert env.tg.sent == []
    gate(env, GROUP_A).release.set()
    await asyncio.wait_for(intake, timeout=2)
    await env.bridge.join()
    assert env.tg.texts() == ["m1", "m2", "m3"]


BACKLOG = 30  # larger than both user_burst (5) and queue_size (20)
DOWNTIME = 1_700_000_000


async def test_backlog_after_downtime_bypasses_rate_limit_in_order(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "model")])
    backlog = [make_update(i, text=f"m{i}", date=DOWNTIME) for i in range(1, BACKLOG + 1)]
    await asyncio.wait_for(env.feed(*backlog), timeout=5)
    assert env.model.calls == [f"m{i}" for i in range(1, BACKLOG + 1)]
    assert env.tg.texts() == [f"model:m{i}" for i in range(1, BACKLOG + 1)]
    assert core_repo.pending() == []


async def test_replayed_inbox_bypasses_rate_limit_in_order(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    # Live-dated, but stashed before a restart: replay must not be rate limited either.
    updates = [make_update(i, text=f"m{i}") for i in range(1, BACKLOG + 1)]
    core_repo.stash([(u.update_id, json.dumps(u.to_dict())) for u in updates], BACKLOG + 1)
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "model")])
    assert await asyncio.wait_for(env.bridge.replay_pending(), timeout=5) == BACKLOG
    await env.bridge.join()
    assert env.tg.texts() == [f"model:m{i}" for i in range(1, BACKLOG + 1)]
    assert core_repo.pending() == []


async def test_user_rate_limit_replies_once_then_silent(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(
        tmp_path,
        core_repo,
        [group("a", GROUP_A, "model")],
        limits={"user_burst": 2, "user_per_minute": 1},
    )
    await env.feed(*(make_update(i, text=f"m{i}") for i in range(1, 5)))
    # The notice is sent at intake, ahead of queued replies.
    assert sorted(env.tg.texts()) == sorted(["model:m1", "model:m2", bridge_mod.RATE_TEXT])
    assert env.model.calls == ["m1", "m2"]
    env.clock.now += 60
    await env.feed(make_update(5, text="m5"), make_update(6, text="m6"))
    assert sorted(env.tg.texts()[3:]) == sorted(["model:m5", bridge_mod.RATE_TEXT])
    assert env.model.calls == ["m1", "m2", "m5"]


async def test_daily_cap_replies_once_and_stops_model_calls(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(
        tmp_path, core_repo, [group("a", GROUP_A, "model")], limits={"daily_model_calls": 1}
    )
    await env.feed(*(make_update(i, text=f"m{i}") for i in range(1, 4)))
    assert env.model.calls == ["m1"]
    assert env.tg.texts() == ["model:m1", bridge_mod.DAILY_TEXT]


async def test_daily_cap_is_not_swallowed_by_model_error_handling(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(
        tmp_path, core_repo, [group("a", GROUP_A, "careful")], limits={"daily_model_calls": 1}
    )
    await env.feed(make_update(1, text="m1"), make_update(2, text="m2"))
    assert env.tg.texts() == ["model:m1", bridge_mod.DAILY_TEXT]


# --- idempotency (#9) and shutdown (#14) ---


async def test_redelivered_update_is_not_answered_twice(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A)])
    await env.feed(make_update(1, text="once"))
    restarted = build(tmp_path, core_repo, [group("a", GROUP_A)])
    await restarted.feed(make_update(1, text="once"))
    assert await restarted.bridge.replay_pending() == 0
    assert env.tg.texts() + restarted.tg.texts() == ["once"]


async def test_restart_mid_processing_answers_exactly_once(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "gate")])
    await env.bridge.receive([make_update(1, text="m1"), make_update(2, text="m2")], 3)
    await asyncio.sleep(0)
    assert not await env.bridge.drain(grace_s=0.01)  # stop arrives while m1 is in the handler
    assert env.tg.sent == []
    assert [uid for uid, _ in core_repo.pending()] == [1, 2]
    assert json.loads(core_repo.pending()[0][1])["update_id"] == 1

    restarted = build(tmp_path, core_repo, [group("a", GROUP_A)])
    assert await restarted.bridge.replay_pending() == 2
    await restarted.bridge.join()
    assert restarted.tg.texts() == ["m1", "m2"]
    assert core_repo.pending() == []


async def test_unparsable_inbox_row_is_dead_lettered_and_rest_replayed(
    tmp_path: Path, core_repo: CoreRepository, caplog: pytest.LogCaptureFixture
) -> None:
    good = [make_update(i, text=f"m{i}") for i in (1, 3)]
    rows = [(u.update_id, json.dumps(u.to_dict())) for u in good]
    core_repo.stash([rows[0], (2, "{not json"), rows[1]], 4)
    env = build(tmp_path, core_repo, [group("a", GROUP_A)])
    assert await env.bridge.replay_pending() == 2
    await env.bridge.join()
    assert env.tg.texts() == ["m1", "m3"]
    assert core_repo.pending() == []
    assert core_repo.dead_letters() == [2]
    record = next(r for r in caplog.records if r.getMessage() == "update.dead_lettered")
    assert record.levelno == logging.ERROR
    assert record.update_id == 2  # type: ignore[attr-defined]
    # The next start skips it instead of failing again.
    assert await build(tmp_path, core_repo, [group("a", GROUP_A)]).bridge.replay_pending() == 0


async def test_drain_waits_for_in_flight_message(tmp_path: Path, core_repo: CoreRepository) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "gate")])
    gate(env, GROUP_A).delays = {"m1": 0.02}
    await env.bridge.receive([make_update(1, text="m1")], 2)
    await asyncio.sleep(0)  # m1 is in the handler when the drain starts
    assert await env.bridge.drain(grace_s=1)
    assert env.tg.texts() == ["m1"]
    assert core_repo.pending() == []


async def test_drain_finishes_in_flight_but_starts_nothing_new(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "gate")])
    handler = gate(env, GROUP_A)
    handler.delays = {"m1": 0.05, "m2": 0.0}
    await env.bridge.receive([make_update(1, text="m1"), make_update(2, text="m2")], 3)
    await asyncio.sleep(0)  # m1 is in the handler, m2 is queued
    assert await env.bridge.drain(grace_s=1)
    assert env.tg.texts() == ["m1"]
    assert handler.started == ["m1"]
    assert [uid for uid, _ in core_repo.pending()] == [2]


async def test_reply_failure_is_logged_not_raised(
    tmp_path: Path,
    core_repo: CoreRepository,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A)])

    async def fail(*args: object) -> None:
        raise BadRequest("message is too long")

    async def forbid(*args: object) -> None:
        raise Forbidden("bot was kicked")

    monkeypatch.setattr(env.tg, "send", fail)
    monkeypatch.setattr(env.tg, "answer_callback", fail)
    monkeypatch.setattr(env.tg, "leave_chat", forbid)
    await env.feed(make_update(1), callback_update(2), make_update(3, chat_id=-5))
    events = [r.getMessage() for r in caplog.records]
    assert {"reply.failed", "callback.answer_failed", "chat.leave_failed"} <= set(events)
    assert all(core_repo.is_processed(i) for i in (1, 2, 3))


async def test_worker_survives_storage_error(
    tmp_path: Path,
    core_repo: CoreRepository,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A)])
    real = core_repo.complete_many
    calls: list[Sequence[int]] = []

    def flaky(update_ids: Sequence[int]) -> int:
        calls.append(update_ids)
        if len(calls) == 1:
            raise OSError("disk full")
        return real(update_ids)

    monkeypatch.setattr(core_repo, "complete_many", flaky)
    await env.feed(make_update(1, text="lost"), make_update(2, text="ok"))
    assert env.tg.texts() == ["ok"]
    assert any(r.getMessage() == "worker.job_failed" for r in caplog.records)
    assert [uid for uid, _ in core_repo.pending()] == [1]


# --- media groups (#16) ---


def album_part(
    update_id: int, caption: str | None = None, group_id: str = "g1", chat_id: int = GROUP_A
) -> Update:
    return make_update(
        update_id,
        chat_id=chat_id,
        text=None,
        photo=True,
        caption=caption,
        media_group_id=group_id,
    )


@pytest.fixture
def short_album_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge_mod, "ALBUM_WINDOW_S", 0.05)


@pytest.mark.usefixtures("short_album_window")
async def test_album_parts_become_one_message(tmp_path: Path, core_repo: CoreRepository) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "count")])
    # Split across two getUpdates batches, caption on a later part.
    await env.bridge.receive([album_part(1), album_part(2, caption="2 potong")], 3)
    await env.bridge.receive([album_part(3)], 4)
    await asyncio.wait_for(env.bridge.join(), timeout=2)
    assert env.tg.texts() == ["photos=3 text=2 potong"]
    assert all(core_repo.is_processed(i) for i in (1, 2, 3))
    assert core_repo.pending() == []


@pytest.mark.usefixtures("short_album_window")
async def test_album_keeps_its_place_in_the_chat_queue(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "count")])
    await env.feed(album_part(1), make_update(2, text="after"), album_part(3))
    assert env.tg.texts() == ["photos=2 text=None", "photos=0 text=after"]


@pytest.mark.usefixtures("short_album_window")
async def test_album_part_after_the_window_is_its_own_message(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "count")])
    await env.feed(album_part(1), album_part(2))
    await env.feed(album_part(3))
    assert env.tg.texts() == ["photos=2 text=None", "photos=1 text=None"]


@pytest.mark.usefixtures("short_album_window")
async def test_album_closes_at_ten_parts(tmp_path: Path, core_repo: CoreRepository) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "count")])
    await env.feed(*(album_part(i) for i in range(1, 12)))
    assert env.tg.texts() == ["photos=10 text=None", "photos=1 text=None"]


@pytest.mark.usefixtures("short_album_window")
async def test_albums_in_different_chats_stay_apart(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "count"), group("b", GROUP_B, "count")])
    other = make_update(2, chat_id=GROUP_B, text=None, photo=True, media_group_id="g1")
    await env.feed(album_part(1), other, album_part(3))
    assert env.tg.texts(GROUP_A) == ["photos=2 text=None"]
    assert env.tg.texts(GROUP_B) == ["photos=1 text=None"]


@pytest.mark.usefixtures("short_album_window")
async def test_unfinished_album_replays_as_one_message(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    core_repo.stash(
        [(i, json.dumps(album_part(i, caption="c" if i == 1 else None).to_dict())) for i in (1, 2)],
        3,
    )
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "count")])
    assert await env.bridge.replay_pending() == 2
    await asyncio.wait_for(env.bridge.join(), timeout=2)
    assert env.tg.texts() == ["photos=2 text=c"]
    assert core_repo.pending() == []


# --- outgoing kinds and scheduled jobs (#18) ---


def outgoing(env: Env) -> OutgoingHandler:
    route = env.router.resolve(GROUP_A, None)
    assert route is not None
    assert isinstance(route.handler, OutgoingHandler)
    return route.handler


async def test_notice_answers_the_callback_and_edit_edits(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "out")])
    outgoing(env).out = [Notice("ok"), Edit(7, "edited")]
    await env.feed(callback_update(1))
    assert env.tg.answered == ["cb1"]
    assert env.tg.notices == ["ok"]
    assert env.tg.edits == [(GROUP_A, 7, "edited")]
    assert env.tg.sent == []


async def test_notice_outside_a_callback_is_not_sent(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "out")])
    outgoing(env).out = [Notice("ok")]
    await env.feed(make_update(1))
    assert (env.tg.sent, env.tg.answered) == ([], [])


async def test_on_sent_gets_message_id_and_its_failure_is_contained(
    tmp_path: Path, core_repo: CoreRepository, caplog: pytest.LogCaptureFixture
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "out")])
    seen: list[int] = []

    def broken(_: int) -> None:
        raise RuntimeError("db gone")

    outgoing(env).out = [Reply("one", on_sent=broken), Reply("two", on_sent=seen.append)]
    await env.feed(make_update(1))
    assert env.tg.texts() == ["one", "two"]
    assert seen == [1002]
    assert any(r.getMessage() == "reply.on_sent_failed" for r in caplog.records)


async def test_edit_failure_is_logged(
    tmp_path: Path,
    core_repo: CoreRepository,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "out")])

    async def fail(*args: object) -> None:
        raise BadRequest("message to edit not found")

    monkeypatch.setattr(env.tg, "edit", fail)
    outgoing(env).out = [Edit(7, "x"), Reply("after")]
    await env.feed(make_update(1))
    assert env.tg.texts() == ["after"]
    assert any(r.getMessage() == "reply.failed" for r in caplog.records)


async def test_scheduled_job_output_goes_to_its_group(
    tmp_path: Path, core_repo: CoreRepository, caplog: pytest.LogCaptureFixture
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "out", thread_id=5)])
    route = env.router.resolve(GROUP_A, 5)
    assert route is not None
    assert isinstance(route.handler, OutgoingHandler)
    runs = 0
    done = asyncio.Event()

    async def run() -> list[Outgoing]:
        nonlocal runs
        runs += 1
        if runs == 1:
            raise RuntimeError("first run fails")
        done.set()
        return [Reply("tick"), Edit(9, "edited")]

    route.handler.job = ScheduledJob("tick", timedelta(seconds=0.01), run)
    env.bridge.start_jobs()
    await asyncio.wait_for(done.wait(), timeout=2)
    await asyncio.sleep(0)
    assert env.tg.sent[0] == (GROUP_A, 5, "tick")
    assert env.tg.edits[0] == (GROUP_A, 9, "edited")
    assert any(r.getMessage() == "job.failed" for r in caplog.records)
    await env.bridge.drain(1)
    after = runs
    await asyncio.sleep(0.05)
    assert runs == after


async def _album_behind_a_busy_worker(env: Env, intake: Any) -> GateHandler:
    handler = gate(env, GROUP_A)
    task = asyncio.create_task(intake)
    # Far past the album window while intake waits for queue room behind a running job.
    await asyncio.sleep(0.2)
    handler.release.set()
    await asyncio.wait_for(task, timeout=2)
    await asyncio.wait_for(env.bridge.join(), timeout=2)
    return handler


@pytest.mark.usefixtures("short_album_window")
async def test_album_stays_whole_under_backpressure(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "gate")], limits={"queue_size": 1})
    await env.bridge.receive([make_update(1, text="x")], 2)
    await asyncio.sleep(0.01)  # the worker takes "x" and blocks on it
    await env.bridge.receive([make_update(2, text="y")], 3)  # fills the queue
    parts = [album_part(3, caption="alb"), album_part(4), album_part(5)]
    handler = await _album_behind_a_busy_worker(env, env.bridge.receive(parts, 6))
    assert handler.started == ["x", "y", "alb"]
    assert env.tg.texts() == ["x", "y", "photo received"]
    assert all(core_repo.is_processed(i) for i in range(1, 6))


@pytest.mark.usefixtures("short_album_window")
async def test_album_stays_whole_on_replay_behind_a_busy_worker(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    updates = [
        make_update(1, text="x"),
        make_update(2, text="y"),
        album_part(3, caption="alb"),
        album_part(4),
        album_part(5),
    ]
    core_repo.stash([(u.update_id, json.dumps(u.to_dict())) for u in updates], 6)
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "gate")], limits={"queue_size": 1})
    handler = await _album_behind_a_busy_worker(env, env.bridge.replay_pending())
    assert handler.started == ["x", "y", "alb"]
    assert env.tg.texts() == ["x", "y", "photo received"]
    assert core_repo.pending() == []


@pytest.mark.usefixtures("short_album_window")
async def test_rate_limited_album_drops_its_later_parts(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(
        tmp_path,
        core_repo,
        [group("a", GROUP_A, "count")],
        limits={"user_burst": 1, "user_per_minute": 0.001},
    )
    await env.feed(make_update(1, text="t"))
    await env.feed(album_part(2), album_part(3), album_part(4))
    assert env.tg.texts() == ["photos=0 text=t", bridge_mod.RATE_TEXT]
    assert all(core_repo.is_processed(i) for i in range(1, 5))
    await asyncio.sleep(0.1)  # window over: the marker is gone
    assert env.bridge._rejected_albums == {}


# --- callbacks outside the chat queue, drain and edits (#18 review) ---


async def test_callback_is_answered_while_a_slow_message_runs(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "gate")])
    handler = gate(env, GROUP_A)
    await env.bridge.receive([make_update(1, text="slow")], 2)
    for _ in range(5):
        await asyncio.sleep(0)
    assert handler.started == ["slow"]
    await env.bridge.receive([callback_update(2)], 3)
    assert env.tg.answered == ["cb2"]
    assert env.tg.texts() == ["callback: yes"]
    assert [u for u, _ in core_repo.pending()] == [1]
    handler.release.set()
    await asyncio.wait_for(env.bridge.join(), timeout=2)
    assert env.tg.texts() == ["callback: yes", "slow"]


async def test_drain_lets_a_running_job_finish_and_send(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "out")])
    started, release = asyncio.Event(), asyncio.Event()

    async def run() -> list[Outgoing]:
        started.set()
        await release.wait()
        return [Edit(9, "saved")]

    outgoing(env).job = ScheduledJob("tick", timedelta(seconds=0.01), run)
    env.bridge.start_jobs()
    await asyncio.wait_for(started.wait(), timeout=2)
    draining = asyncio.create_task(env.bridge.drain(2))
    await asyncio.sleep(0.02)
    assert not draining.done()
    release.set()
    assert await draining
    assert env.tg.edits == [(GROUP_A, 9, "saved")]


async def test_unchanged_edit_is_not_a_failure(
    tmp_path: Path,
    core_repo: CoreRepository,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "out")])

    async def same(*args: object) -> None:
        raise BadRequest("Message is not modified: specified new message content is the same")

    monkeypatch.setattr(env.tg, "edit", same)
    outgoing(env).out = [Edit(7, "x")]
    await env.feed(make_update(1))
    assert not any(r.getMessage() == "reply.failed" for r in caplog.records)


async def _block_chat_b(env: Env) -> GateHandler:
    """Chat B's worker blocks on one job and its queue (size 1) is full."""
    handler = gate(env, GROUP_B)
    # Backlog dates: chat B's own messages are never rate limited here.
    await env.bridge.receive([make_update(1, chat_id=GROUP_B, text="b1", date=1)], 2)
    await asyncio.sleep(0.01)
    await env.bridge.receive([make_update(2, chat_id=GROUP_B, text="b2", date=1)], 3)
    return handler


async def _release_after(handler: GateHandler, intake: Any) -> None:
    task = asyncio.create_task(intake)
    await asyncio.sleep(0.2)  # far past the album window while intake waits on chat B
    handler.release.set()
    await asyncio.wait_for(task, timeout=2)


@pytest.mark.usefixtures("short_album_window")
async def test_album_stays_whole_while_another_chat_holds_back_intake(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    groups = [group("a", GROUP_A, "count"), group("b", GROUP_B, "gate")]
    env = build(tmp_path, core_repo, groups, limits={"queue_size": 1})
    handler = await _block_chat_b(env)
    batch = [
        album_part(3, caption="alb"),
        make_update(4, chat_id=GROUP_B, text="b3", date=1),
        album_part(5),
    ]
    await _release_after(handler, env.bridge.receive(batch, 6))
    await asyncio.wait_for(env.bridge.join(), timeout=2)
    assert [t for c, _, t in env.tg.sent if c == GROUP_A] == ["photos=2 text=alb"]
    assert core_repo.pending() == []


@pytest.mark.usefixtures("short_album_window")
async def test_rejected_album_is_remembered_while_intake_is_held_back(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    groups = [group("a", GROUP_A, "count"), group("b", GROUP_B, "gate")]
    limits = {"queue_size": 1, "user_burst": 1, "user_per_minute": 1}
    env = build(tmp_path, core_repo, groups, limits=limits)
    await env.feed(make_update(10, text="t"))  # spends chat A's only token
    handler = await _block_chat_b(env)
    batch = [album_part(11), make_update(12, chat_id=GROUP_B, text="b3", date=1), album_part(13)]
    task = asyncio.create_task(env.bridge.receive(batch, 14))
    await asyncio.sleep(0.2)
    # A token is back by the time the last part is admitted: only the memory can drop it.
    env.clock.now += 120
    handler.release.set()
    await asyncio.wait_for(task, timeout=2)
    await asyncio.wait_for(env.bridge.join(), timeout=2)
    assert [t for c, _, t in env.tg.sent if c == GROUP_A] == [
        "photos=0 text=t",
        bridge_mod.RATE_TEXT,
    ]
    assert core_repo.pending() == []


@pytest.mark.usefixtures("short_album_window")
async def test_album_parts_are_completed_in_one_transaction(
    tmp_path: Path, core_repo: CoreRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "count")])
    real = core_repo.complete_many
    calls: list[list[int]] = []

    def spy(update_ids: Sequence[int]) -> int:
        calls.append(list(update_ids))
        return real(update_ids)

    monkeypatch.setattr(core_repo, "complete_many", spy)
    await env.feed(album_part(1), album_part(2), album_part(3))
    assert calls == [[1, 2, 3]]


@pytest.mark.usefixtures("short_album_window")
async def test_album_of_documents_reaches_the_handler_merged(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "count")])
    docs = [
        make_update(
            i,
            text=None,
            media_group_id="docs",
            document={"file_id": f"d{i}", "mime_type": "image/png", "file_size": 100},
        )
        for i in (1, 2, 3)
    ]
    await env.feed(*docs)
    assert env.tg.texts() == ["photos=0 text=None documents=3"]


async def test_commands_are_registered_once_per_chat(
    tmp_path: Path, core_repo: CoreRepository, caplog: pytest.LogCaptureFixture
) -> None:
    env = build(
        tmp_path,
        core_repo,
        [
            group("a", GROUP_A, "menu"),
            group("a-topic", GROUP_A, "menu", thread_id=3),
            group("b", GROUP_B, "menu"),
            group("c", -1003),  # echo: no commands, so no call
        ],
    )
    env.tg.command_errors = [TimedOut()]
    await env.bridge.register_commands()
    # The first chat failed: logged, not raised, and the others still get their menu.
    assert env.tg.commands == {GROUP_B: ("today", "week")}
    assert [r.getMessage() for r in caplog.records if r.levelname == "ERROR"] == [
        "commands.register_failed"
    ]
    await env.bridge.register_commands()
    assert env.tg.commands == {GROUP_A: ("today", "week"), GROUP_B: ("today", "week")}


async def test_forbidden_send_is_logged_once_a_day_per_chat(
    tmp_path: Path,
    core_repo: CoreRepository,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "out")])

    async def kicked(*args: object) -> int:
        raise Forbidden("bot was kicked from the group chat")

    monkeypatch.setattr(env.tg, "send", kicked)

    def failures() -> int:
        return sum(r.getMessage() == "reply.failed" for r in caplog.records)

    for _ in range(3):  # e.g. the recap retried every minute
        await env.bridge._deliver(GROUP_A, None, [Reply("recap")])
    assert failures() == 1
    await env.bridge._deliver(GROUP_B, None, [Reply("recap")])
    assert failures() == 2
    env.clock.now += 86400
    await env.bridge._deliver(GROUP_A, None, [Reply("recap")])
    assert failures() == 3


# --- admin alerts (#29) ---

ADMIN_CHAT = -4242


async def test_admin_chat_is_never_left_or_routed(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(tmp_path, core_repo, [group("a", GROUP_A, "model")], admin_chat_id=ADMIN_CHAT)
    await env.feed(make_update(1, chat_id=ADMIN_CHAT, text="status?"))
    assert env.tg.left == []
    assert env.model.calls == []
    assert env.tg.sent == []


async def test_repeated_handler_failures_alert_once_without_message_text(
    tmp_path: Path, core_repo: CoreRepository
) -> None:
    env = build(tmp_path, core_repo, [group("fam", GROUP_A, "boom")], admin_chat_id=ADMIN_CHAT)
    await env.feed(make_update(1, text="secret meal 1"), make_update(2, text="secret meal 2"))
    await env.bridge.alerts.flush()
    assert env.tg.texts(ADMIN_CHAT) == []
    await env.feed(*(make_update(i, text=f"secret meal {i}") for i in range(3, 8)))
    await env.bridge.alerts.flush()
    alerts = env.tg.texts(ADMIN_CHAT)
    assert len(alerts) == 1
    assert "fam" in alerts[0]
    assert "secret" not in alerts[0]
    assert str(ALICE) not in alerts[0]


async def test_repeated_timeouts_alert_once(tmp_path: Path, core_repo: CoreRepository) -> None:
    env = build(
        tmp_path,
        core_repo,
        [group("fam", GROUP_A, "gate")],
        timeout_s=0.02,
        admin_chat_id=ADMIN_CHAT,
    )
    await env.feed(make_update(1, text="stuck"), make_update(2, text="stuck"))
    await env.bridge.alerts.flush()
    assert env.tg.texts(ADMIN_CHAT) == []
    await env.feed(make_update(3, text="stuck"), make_update(4, text="stuck"))
    await env.bridge.alerts.flush()
    alerts = env.tg.texts(ADMIN_CHAT)
    assert len(alerts) == 1
    assert "fam" in alerts[0]
    assert "stuck" not in alerts[0]


async def test_daily_limit_alerts_once(tmp_path: Path, core_repo: CoreRepository) -> None:
    env = build(
        tmp_path,
        core_repo,
        [group("fam", GROUP_A, "model")],
        limits={"daily_model_calls": 1},
        admin_chat_id=ADMIN_CHAT,
    )
    await env.feed(*(make_update(i, text=f"m{i}") for i in range(1, 4)))
    await env.bridge.alerts.flush()
    alerts = env.tg.texts(ADMIN_CHAT)
    assert len(alerts) == 1
    assert "fam" in alerts[0]
    assert "1 model calls" in alerts[0]
    env.clock.now += 3601
    await env.feed(make_update(5, text="m5"))
    await env.bridge.alerts.flush()
    assert len(env.tg.texts(ADMIN_CHAT)) == 1


async def test_repeated_job_failures_alert(tmp_path: Path, core_repo: CoreRepository) -> None:
    env = build(tmp_path, core_repo, [group("fam", GROUP_A, "out")], admin_chat_id=ADMIN_CHAT)
    route = env.router.resolve(GROUP_A, None)
    assert route is not None
    assert isinstance(route.handler, OutgoingHandler)
    runs = 0
    failed = asyncio.Event()

    async def run() -> list[Outgoing]:
        nonlocal runs
        runs += 1
        if runs >= bridge_mod.REPEATED_FAILURES:
            failed.set()
        raise RuntimeError("db gone")

    route.handler.job = ScheduledJob("recap", timedelta(seconds=0.01), run)
    env.bridge.start_jobs()
    await asyncio.wait_for(failed.wait(), timeout=2)
    await asyncio.sleep(0)
    await env.bridge.drain(1)
    await env.bridge.alerts.flush()
    assert len(env.tg.texts(ADMIN_CHAT)) == 1
    assert "recap" in env.tg.texts(ADMIN_CHAT)[0]
