"""#22 and #24: commands and presets, answered from the database without a model call."""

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
        "/presets",
        "/eat pagi",
        "/save pagi",
        "/delpreset pagi",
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
    assert names == ["today", "week", "target", "undo", "save", "eat", "presets", "delpreset"]
    for c in env.handler.commands():
        assert c.name.isascii()
        assert c.name.islower()
        assert 3 <= len(c.description) <= 256


# --- #24 ---


async def save(env: Env, update_id: int, name: str, reply_to: int, **kw: Any) -> Reply:
    return await command(env, update_id, f"/save {name}", reply_to=reply_to, **kw)


async def test_eat_logs_an_identical_meal_every_time_without_a_model_call(env: Env) -> None:
    bot_message = await log_meal(env, 1)
    saved = await save(env, 2, "sarapan-biasa", bot_message)
    assert saved.text == (
        "⭐ Preset sarapan-biasa disimpan: 1 item, 100 kkal. Catat lagi dengan /eat sarapan-biasa"
    )
    calls = len(env.model.calls)
    meals = []
    for update_id in (3, 4, 5):
        reply = await command(env, update_id, "/eat sarapan-biasa")
        assert reply.text.startswith(render.preset_header("sarapan-biasa") + "\n• nasi goreng")
        assert reply.buttons == ()
        assert reply.on_sent is not None
        reply.on_sent(7000 + update_id)
        meal = env.repo.meal_by_source(GROUP_A, update_id * 10)
        assert meal is not None
        meals.append(meal)
    assert len(env.model.calls) == calls
    first = meals[0]
    for meal in meals:
        assert meal.status == "confirmed"
        assert (
            meal.items,
            meal.assumptions,
            meal.total_kcal,
            meal.protein_g,
            meal.carbs_g,
            meal.fat_g,
        ) == (
            first.items,
            first.assumptions,
            first.total_kcal,
            first.protein_g,
            first.carbs_g,
            first.fat_g,
        )
    assert [m.bot_message_id for m in meals] == [7003, 7004, 7005]
    today = await command(env, 6, "/today")
    assert "Total: 400 kkal" in today.text  # the original meal and three presets


async def test_replayed_eat_logs_once(env: Env) -> None:
    await save(env, 2, "pagi", await log_meal(env, 1))
    first = await command(env, 3, "/eat pagi")
    again = await command(env, 3, "/eat pagi")
    assert again.text == first.text
    assert len(env.repo.counted_meals(ALICE, NOON_WIB.date(), NOON_WIB.date(), WIB)) == 2


async def test_save_also_accepts_a_reply_to_the_users_own_message(env: Env) -> None:
    await log_meal(env, 1)
    await save(env, 2, "pagi", 10)  # message id of the user's own meal message
    assert [p.name for p in env.repo.presets(ALICE)] == ["pagi"]


async def test_save_needs_a_reply_to_a_meal(env: Env) -> None:
    await log_meal(env, 1)
    assert (await command(env, 2, "/save pagi")).text == render.SAVE_NEEDS_REPLY_TEXT
    assert (await save(env, 3, "pagi", 424242)).text == render.SAVE_NEEDS_REPLY_TEXT
    assert env.repo.presets(ALICE) == []


async def test_save_refuses_someone_elses_meal(env: Env) -> None:
    bob_message = await log_meal(env, 1, user_id=BOB)
    assert (await save(env, 2, "pagi", bob_message)).text == render.SAVE_NOT_OWN_TEXT
    assert env.repo.presets(ALICE) == []


async def test_save_refuses_a_deleted_meal(env: Env) -> None:
    bot_message = await log_meal(env, 1)
    await command(env, 2, "/undo")
    assert (await save(env, 3, "pagi", bot_message)).text == render.SAVE_NEEDS_REPLY_TEXT


async def test_save_again_overwrites_the_preset(env: Env) -> None:
    await save(env, 2, "pagi", await log_meal(env, 1))
    second = await save(env, 4, "Pagi", await log_meal(env, 3))
    assert second.text.startswith("⭐ Preset pagi diperbarui: 1 item, 200 kkal.")
    [preset] = env.repo.presets(ALICE)
    assert preset.total_kcal == 200


@pytest.mark.parametrize(
    "name", ["", "-pagi", "pagi pagi", "nasi/goreng", "x" * 33, "pági", "a\nb", "<b>"]
)
@pytest.mark.parametrize("verb", ["save", "eat", "delpreset"])
async def test_preset_names_are_validated(env: Env, verb: str, name: str) -> None:
    bot_message = await log_meal(env, 1)
    reply = await command(env, 2, f"/{verb} {name}", reply_to=bot_message)
    assert reply.text == render.PRESET_NAME_TEXT
    assert env.repo.presets(ALICE) == []


async def test_presets_lists_and_delpreset_removes(env: Env) -> None:
    assert (await command(env, 1, "/presets")).text == render.PRESETS_EMPTY_TEXT
    await save(env, 3, "siang", await log_meal(env, 2))
    await save(env, 5, "pagi", await log_meal(env, 4))
    listing = await command(env, 6, "/presets")
    assert listing.text.splitlines() == [
        "⭐ Presetmu",
        "• pagi — 200 kkal",
        "• siang — 100 kkal",
        "Catat dengan /eat <nama>, hapus dengan /delpreset <nama>.",
    ]
    # Presets belong to their user.
    assert (await command(env, 7, "/presets", user_id=BOB)).text == render.PRESETS_EMPTY_TEXT
    assert (await command(env, 8, "/eat pagi", user_id=BOB)).text == render.preset_missing_text(
        "pagi"
    )
    assert (await command(env, 9, "/delpreset pagi")).text == render.preset_deleted_text("pagi")
    assert (await command(env, 10, "/delpreset pagi")).text == render.preset_missing_text("pagi")
    assert (await command(env, 11, "/eat pagi")).text == render.preset_missing_text("pagi")
    assert [p.name for p in env.repo.presets(ALICE)] == ["siang"]


async def test_undo_skips_a_meal_whose_reply_never_went_out(env: Env) -> None:
    seen = await log_meal(env, 1)
    await env.handler.handle_message(msg(2, "nasi"))  # reply lost: unseen, never counted
    out = await env.handler.handle_message(msg(3, "/undo"))
    assert out[1] == Edit(seen, render.CANCELLED_TEXT)
    meals = [env.repo.meal_by_source(GROUP_A, source) for source in (10, 20)]
    assert [m.status if m else None for m in meals] == ["deleted", "pending"]


async def test_replayed_undo_deletes_nothing_more(env: Env) -> None:
    await log_meal(env, 1)
    second = await log_meal(env, 2)
    first_out = await env.handler.handle_message(msg(3, "/undo"))
    # The same /undo again, as after a crash before its update was marked done.
    again = await env.handler.handle_message(msg(3, "/undo"))
    assert again == first_out
    assert again[1] == Edit(second, render.CANCELLED_TEXT)
    meals = [env.repo.meal_by_source(GROUP_A, source) for source in (10, 20)]
    assert [m.status if m else None for m in meals] == ["pending", "deleted"]


@pytest.mark.parametrize("body", ["/today@other_bot", "/start@other_bot", "/undo@Other_Bot"])
async def test_command_for_another_bot_is_ignored(env: Env, body: str) -> None:
    await log_meal(env, 1)
    assert await env.handler.handle_message(msg(2, body)) == []
    assert (m := env.repo.meal_by_source(GROUP_A, 10)) is not None
    assert m.status == "pending"


@pytest.mark.parametrize("body", ["/today@family_bot", "/today@Family_Bot"])
async def test_command_addressed_to_this_bot_is_answered(env: Env, body: str) -> None:
    reply = await command(env, 1, body)
    assert reply.text.startswith("Belum ada catatan hari ini")


async def test_unknown_command_for_this_bot_keeps_the_fixed_reply(env: Env) -> None:
    assert (await command(env, 1, "/start@family_bot")).text == render.OUT_OF_SCOPE_TEXT
