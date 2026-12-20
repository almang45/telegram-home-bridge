"""#22: commands answered from the database without a model call."""

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bridge.core.updates import Edit, Incoming, Reply, from_update
from bridge.handlers.calorie import render
from tests.fakes import ALICE, BOB, GROUP_A, make_update
from tests.test_calorie_handler import (
    NOON_WIB,
    WIB,
    Env,
    build_env,
    item,
    meal_payload,
    only_reply,
    press,
)


@pytest.fixture
def env(tmp_path: Path) -> Env:
    # Enough scripted estimates for the meals each test logs; commands must not consume any.
    return build_env(tmp_path, *(meal_payload(item(kcal=100 * n)) for n in range(1, 10)))


def msg(
    update_id: int,
    body: str,
    *,
    user_id: int = ALICE,
    at: datetime = NOON_WIB,
    reply_to: int | None = None,
) -> Incoming:
    inc = from_update(
        make_update(
            update_id, text=body, user_id=user_id, date=int(at.timestamp()), reply_to=reply_to
        )
    )
    assert inc is not None
    return inc


async def log_meal(env: Env, update_id: int, *, user_id: int = ALICE, **kw: Any) -> int:
    """Log a meal by text; returns the bot message id its reply was sent as."""
    sent_as = 5000 + update_id
    out = await env.handler.handle_message(msg(update_id, "nasi", user_id=user_id, **kw))
    only_reply(out, sent_as=sent_as)
    return sent_as


async def command(env: Env, update_id: int, body: str, **kw: Any) -> Reply:
    calls = len(env.model.calls)
    out = await env.handler.handle_message(msg(update_id, body, **kw))
    assert len(env.model.calls) == calls, "a command made a model call"
    reply = out[0]
    assert isinstance(reply, Reply)
    assert reply.reply_to_message_id == update_id * 10
    return reply


# --- #22 ---


@pytest.mark.parametrize(
    "body",
    [
        "/today",
        "/week",
        "/target 1800",
        "/target",
        "/undo",
        "/TODAY@family_bot",
    ],
)
async def test_every_command_is_answered_without_a_model_call(tmp_path: Path, body: str) -> None:
    env = build_env(tmp_path)  # no scripted response: any model call would fail the test
    out = await env.handler.handle_message(msg(1, body))
    assert out
    assert env.model.calls == []
    assert all(o.text != render.OUT_OF_SCOPE_TEXT for o in out)


async def test_unknown_command_keeps_the_fixed_reply(env: Env) -> None:
    assert (await command(env, 1, "/start")).text == render.OUT_OF_SCOPE_TEXT


async def test_today_lists_meals_total_macros_and_remaining(env: Env) -> None:
    await log_meal(env, 1, at=NOON_WIB.replace(hour=7, minute=5))
    await log_meal(env, 2)
    await log_meal(env, 3, user_id=BOB)  # someone else's meal
    await log_meal(env, 4, at=NOON_WIB - timedelta(days=1))  # yesterday
    reply = await command(env, 5, "/today")
    assert reply.text.splitlines() == [
        "📋 Hari ini (Min 20/12)",
        "• 07:05 nasi goreng — 100 kkal",
        "• 12:00 nasi goreng — 200 kkal",
        "Total: 300 kkal",
        "Protein 24 g · Karbo 140 g · Lemak 40 g",
        "Target: 2.000 kkal (sisa 1.700 kkal)",
    ]


async def test_today_without_meals_says_so(env: Env) -> None:
    reply = await command(env, 1, "/today")
    assert reply.text == "Belum ada catatan hari ini (Min 20/12). Target: 2.000 kkal."


async def test_week_shows_seven_local_days_and_the_average(env: Env) -> None:
    # 00:30 WIB on Thursday 17 Dec is still Wednesday in UTC: it belongs to Thursday.
    await log_meal(env, 1, at=datetime(2026, 12, 17, 0, 30, tzinfo=WIB))
    await log_meal(env, 2, at=datetime(2026, 12, 20, 8, 0, tzinfo=WIB))
    await log_meal(env, 3, at=datetime(2026, 12, 20, 19, 0, tzinfo=WIB))
    await log_meal(env, 4, at=datetime(2026, 12, 13, 12, 0, tzinfo=WIB))  # 8 days ago
    reply = await command(env, 5, "/week")
    assert reply.text.splitlines() == [
        "📅 7 hari terakhir",
        "Sen 14/12: —",
        "Sel 15/12: —",
        "Rab 16/12: —",
        "Kam 17/12: 100 kkal",
        "Jum 18/12: —",
        "Sab 19/12: —",
        "Min 20/12: 500 kkal",
        "Rata-rata: 300 kkal/hari (2 hari tercatat) · target 2.000 kkal",
    ]


async def test_week_without_meals(env: Env) -> None:
    reply = await command(env, 1, "/week")
    assert reply.text.splitlines()[-1] == "Belum ada catatan dalam 7 hari terakhir."


async def test_target_sets_the_daily_target(env: Env) -> None:
    await log_meal(env, 1)
    reply = await command(env, 2, "/target 1800")
    assert reply.text == (
        "🎯 Target harian sekarang 1.800 kkal.\nHari ini: 100 / 1.800 kkal (sisa 1.700 kkal)"
    )
    assert (user := env.repo.user(ALICE)) is not None
    assert user.daily_target_kcal == 1800
    today = await command(env, 3, "/today")
    assert today.text.endswith("Target: 1.800 kkal (sisa 1.700 kkal)")


@pytest.mark.parametrize(
    "body",
    ["/target", "/target 999", "/target 5001", "/target abc", "/target 1e4", "/target " + "9" * 40],
)
async def test_target_outside_the_range_is_refused(env: Env, body: str) -> None:
    reply = await command(env, 1, body)
    assert reply.text == render.target_usage_text(2000)
    assert "1.000-5.000" in reply.text
    assert (user := env.repo.user(ALICE)) is not None
    assert user.daily_target_kcal == 2000


@pytest.mark.parametrize("kcal", [render.TARGET_MIN_KCAL, render.TARGET_MAX_KCAL])
async def test_target_range_is_inclusive(env: Env, kcal: int) -> None:
    await command(env, 1, f"/target {kcal}")
    assert (user := env.repo.user(ALICE)) is not None
    assert user.daily_target_kcal == kcal


async def test_undo_deletes_only_the_senders_latest_meal(env: Env) -> None:
    await log_meal(env, 1)  # Alice 100
    alice_latest = await log_meal(env, 2)  # Alice 200
    bob_latest = await log_meal(env, 3, user_id=BOB)  # Bob 300, logged after Alice's
    out = await env.handler.handle_message(msg(4, "/undo"))
    assert out == [
        Reply(
            "↩️ Dihapus: nasi goreng — 200 kkal\nHari ini: 100 / 2.000 kkal (sisa 1.900 kkal)",
            40,
        ),
        Edit(alice_latest, render.CANCELLED_TEXT),
    ]
    statuses = {
        m: (meal.status if (meal := env.repo.meal_by_source(GROUP_A, m)) else None)
        for m in (10, 20, 30)
    }
    assert statuses == {10: "pending", 20: "deleted", 30: "pending"}
    # Bob's undo takes his own meal, never Alice's remaining one.
    [_, edit] = await env.handler.handle_message(msg(5, "/undo", user_id=BOB))
    assert edit == Edit(bob_latest, render.CANCELLED_TEXT)
    assert (m := env.repo.meal_by_source(GROUP_A, 10)) is not None
    assert m.status == "pending"
    assert (await command(env, 6, "/undo", user_id=BOB)).text == render.UNDO_NOTHING_TEXT


async def test_undone_meal_buttons_no_longer_save_it(env: Env) -> None:
    out = await env.handler.handle_message(msg(1, "nasi"))
    reply = only_reply(out, sent_as=500)
    await command(env, 2, "/undo")
    again = await env.handler.handle_callback(press(3, reply.buttons[0].data))
    assert again[1] == Edit(500, render.CANCELLED_TEXT)
    assert (m := env.repo.meal_by_source(GROUP_A, 10)) is not None
    assert m.status == "deleted"


async def test_undo_with_nothing_logged(env: Env) -> None:
    assert (await command(env, 1, "/undo")).text == render.UNDO_NOTHING_TEXT


def test_commands_are_listed_for_the_menu(env: Env) -> None:
    names = [c.name for c in env.handler.commands()]
    assert names == ["today", "week", "target", "undo"]
    for c in env.handler.commands():
        assert c.name.isascii()
        assert c.name.islower()
        assert 3 <= len(c.description) <= 256
