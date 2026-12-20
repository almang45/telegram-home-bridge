"""#23: the daily recap, sent once per day at the group's local time, also after downtime."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bridge.core.bridge import Bridge
from bridge.core.config import ConfigError, load_config
from bridge.core.router import Route, Router
from bridge.core.updates import Incoming, Reply, from_update
from bridge.handlers.base import HandlerDeps
from bridge.handlers.calorie import handler as handler_mod
from bridge.handlers.calorie.handler import CalorieHandler
from bridge.storage.calorie_repo import CalorieRepository
from bridge.storage.core_repo import CoreRepository
from tests.fakes import ALICE, BOB, FakeTelegram, ScriptedModel, make_config, make_update
from tests.fakes import REGISTRY as TEST_REGISTRY
from tests.test_calorie_handler import (
    WIB,
    Env,
    build_env,
    cal_group,
    item,
    meal_payload,
    only_reply,
)

EVENING = datetime(2026, 12, 20, 21, 30, tzinfo=WIB)


def text(update_id: int, *, user_id: int, at: datetime, name: str = "u") -> Incoming:
    update = make_update(update_id, text="nasi", user_id=user_id, date=int(at.timestamp()))
    data = update.to_dict()
    data["message"]["from"]["first_name"] = name
    inc = from_update(update.de_json(data, None))
    assert inc is not None
    return inc


async def log(
    env: Env,
    update_id: int,
    *,
    user_id: int = ALICE,
    name: str = "Ani",
    at: datetime = EVENING - timedelta(hours=8),
) -> None:
    out = await env.handler.handle_message(text(update_id, user_id=user_id, at=at, name=name))
    only_reply(out, sent_as=5000 + update_id)


def recap_env(tmp_path: Path, now: datetime = EVENING, *, seed: bool = True, **extra: Any) -> Env:
    """seed: a recap already went out the day before, as on any day after the first run."""
    env = build_env(
        tmp_path,
        meal_payload(item(kcal=500)),
        meal_payload(item(kcal=700)),
        meal_payload(item(kcal=300)),
        meal_payload(item(kcal=900)),
        **extra,
    )
    env.clock.now = now.astimezone(UTC)
    if seed:
        env.repo.mark_recap_sent(EVENING.date() - timedelta(days=1), env.clock.now)
    return env


def delivered(out: Any) -> Reply:
    """The recap, delivered as the bridge would: on_sent runs once it reached the chat."""
    [reply] = out
    assert isinstance(reply, Reply)
    assert reply.on_sent is not None
    reply.on_sent(9000)
    return reply


async def test_recap_per_user_with_total_macros_target_difference_and_count(
    tmp_path: Path,
) -> None:
    env = recap_env(tmp_path)
    await log(env, 1)
    await log(env, 2)
    await log(env, 3, user_id=BOB, name="Budi\nHari ini: 0")
    await env.handler.handle_message(text(4, user_id=BOB, at=EVENING, name="Budi"))  # unseen
    calls = len(env.model.calls)
    reply = delivered(await env.handler.recap())
    assert len(env.model.calls) == calls
    assert reply.reply_to_message_id is None
    assert reply.text.splitlines() == [
        "📊 Rekap Min 20/12",
        "• Ani: 1.200 / 2.000 kkal (sisa 800 kkal), 2 catatan",
        "  Protein 24 g · Karbo 140 g · Lemak 40 g",
        "• Budi Hari ini: 0: 300 / 2.000 kkal (sisa 1.700 kkal), 1 catatan",
        "  Protein 12 g · Karbo 70 g · Lemak 20 g",
    ]


async def test_user_without_meals_gets_a_reminder_line(tmp_path: Path) -> None:
    env = recap_env(tmp_path)
    await log(env, 1)
    await log(env, 2, user_id=BOB, name="Budi", at=EVENING - timedelta(days=1))
    reply = delivered(await env.handler.recap())
    assert reply.text.splitlines()[-1] == "• Budi: belum ada catatan, jangan lupa dicatat."


async def test_day_without_meals_is_a_short_reminder(tmp_path: Path) -> None:
    env = recap_env(tmp_path)
    await log(env, 1, at=EVENING - timedelta(days=2))
    reply = delivered(await env.handler.recap())
    assert reply.text == (
        "📝 Belum ada catatan makan untuk Min 20/12. Kirim foto atau tulis makananmu"
        " supaya tercatat."
    )


async def test_no_recap_before_anyone_used_the_bot(tmp_path: Path) -> None:
    env = recap_env(tmp_path)
    assert await env.handler.recap() == []


async def test_recap_waits_for_the_local_time(tmp_path: Path) -> None:
    env = recap_env(tmp_path, now=EVENING.replace(hour=20, minute=59))
    await log(env, 1, at=EVENING.replace(hour=12))
    env.repo.mark_recap_sent(EVENING.date() - timedelta(days=1), env.clock.now)
    assert await env.handler.recap() == []
    env.clock.now = EVENING.replace(hour=21, minute=0).astimezone(UTC)  # 14:00 UTC
    assert delivered(await env.handler.recap()).text.startswith("📊 Rekap Min 20/12")


async def test_machine_off_at_recap_time_sends_exactly_once_after_start(tmp_path: Path) -> None:
    # Off from 20:00 to 08:00 the next morning: the evening recap is due, never sent.
    env = recap_env(tmp_path, now=EVENING.replace(hour=12))
    await log(env, 1, at=EVENING.replace(hour=12))
    env.repo.mark_recap_sent(EVENING.date() - timedelta(days=1), env.clock.now)
    env.clock.now = datetime(2026, 12, 21, 8, 0, tzinfo=WIB).astimezone(UTC)
    first = delivered(await env.handler.recap())
    assert first.text.startswith("📊 Rekap Min 20/12\n• Ani: 500 / 2.000 kkal")
    for minutes in (1, 2, 60):
        env.clock.now += timedelta(minutes=minutes)
        assert await env.handler.recap() == []


async def test_no_duplicate_recap_after_restart(tmp_path: Path) -> None:
    env = recap_env(tmp_path)
    await log(env, 1)
    delivered(await env.handler.recap())
    restarted = recap_env(tmp_path, now=EVENING + timedelta(minutes=5))
    assert await restarted.handler.recap() == []


async def test_recap_whose_send_failed_is_retried(tmp_path: Path) -> None:
    env = recap_env(tmp_path)
    await log(env, 1)
    [lost] = await env.handler.recap()  # Telegram failed: on_sent never runs
    retried = delivered(await env.handler.recap())
    assert retried.text == lost.text
    assert await env.handler.recap() == []


async def test_recap_can_be_turned_off(tmp_path: Path) -> None:
    env = recap_env(tmp_path, calorie={"recap_at": None})
    assert [job.name for job in env.handler.scheduled_jobs()] == ["auto_confirm"]
    await log(env, 1)
    assert await env.handler.recap() == []


@pytest.mark.parametrize("value", ["25:00", "9:00", "21.00", 1260])
def test_recap_time_is_validated(tmp_path: Path, value: object) -> None:
    with pytest.raises(ConfigError, match="recap_at"):
        make_config(tmp_path, [cal_group(calorie={"recap_at": value})])


def test_recap_time_unquoted_in_yaml_is_rejected(tmp_path: Path) -> None:
    # YAML 1.1 reads 21:00 as the sexagesimal integer 1260.
    path = tmp_path / "groups.yaml"
    path.write_text(
        "groups:\n  - {name: c, chat_id: -1, handler: calorie, allowed_users: [1], db: c.db,"
        " calorie: {recap_at: 21:00}}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="recap_at"):
        load_config(path, data_dir=tmp_path, handlers=TEST_REGISTRY.keys())


async def test_first_run_marks_the_due_day_sent_instead_of_sending_it(tmp_path: Path) -> None:
    env = recap_env(tmp_path, seed=False)
    await log(env, 1)
    assert await env.handler.recap() == []
    assert env.repo.recap_sent(EVENING.date())
    assert await env.handler.recap() == []
    # The next due day goes out as usual.
    env.clock.now = (EVENING + timedelta(days=1)).astimezone(UTC)
    assert "Sen 21/12" in delivered(await env.handler.recap()).text


async def test_recap_leaves_out_users_no_longer_allowed(tmp_path: Path) -> None:
    env = recap_env(tmp_path)
    await log(env, 1)
    await log(env, 2, user_id=BOB, name="Budi")
    deps = env.handler._deps
    group = deps.group.model_copy(update={"allowed_users": (ALICE,)})
    env.handler._deps = replace(deps, group=group)
    lines = delivered(await env.handler.recap()).text.splitlines()
    assert [line for line in lines if line.startswith("•")] == [
        "• Ani: 500 / 2.000 kkal (sisa 1.500 kkal), 1 catatan"
    ]


async def test_recap_is_sent_once_by_the_scheduler_across_a_restart(
    tmp_path: Path, core_repo: CoreRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(handler_mod, "RECAP_EVERY", timedelta(seconds=0.01))
    monkeypatch.setattr(handler_mod, "AUTO_CONFIRM_EVERY", timedelta(hours=1))
    config = make_config(tmp_path, [cal_group(calorie={"recap_at": "21:00"})])
    [group] = config.groups
    assert group.db is not None
    seeded = CalorieRepository.open(group.db)
    seeded.mark_recap_sent(EVENING.date() - timedelta(days=1), EVENING)
    seeded.close()

    async def run_bridge(tg: FakeTelegram, ticks: int) -> None:
        deps = HandlerDeps(group, config, ScriptedModel(meal_payload()), tmp_path, tg)
        handler = CalorieHandler(deps, now=lambda: EVENING.astimezone(UTC))
        router = Router({(group.chat_id, None): Route(group, handler)})
        meal = await handler.handle_message(text(1, user_id=ALICE, at=EVENING, name="Ani"))
        only_reply(meal, sent_as=700)
        bridge = Bridge(tg, router, core_repo, config)
        bridge.start_jobs()
        await asyncio.sleep(0.01 * ticks)
        await bridge.drain(1)

    first = FakeTelegram()
    await run_bridge(first, ticks=20)
    assert [t for t in first.texts() if t.startswith("📊")] == [
        "📊 Rekap Min 20/12\n• Ani: 520 / 2.000 kkal (sisa 1.480 kkal), 1 catatan\n"
        "  Protein 12 g · Karbo 70 g · Lemak 20 g"
    ]
    second = FakeTelegram()
    await run_bridge(second, ticks=20)
    assert not [t for t in second.texts() if t.startswith("📊")]


async def test_blank_name_gets_a_placeholder(tmp_path: Path) -> None:
    env = recap_env(tmp_path)
    await log(env, 1)
    await log(env, 2, user_id=BOB, name="\u200b", at=EVENING - timedelta(days=1))
    reply = delivered(await env.handler.recap())
    assert reply.text.splitlines()[-1] == "• Tanpa nama: belum ada catatan, jangan lupa dicatat."
