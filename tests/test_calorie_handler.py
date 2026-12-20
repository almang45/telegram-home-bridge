import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, get_args
from zoneinfo import ZoneInfo

import pytest

from bridge.core import bridge as bridge_mod
from bridge.core.bridge import Bridge
from bridge.core.config import ConfigError
from bridge.core.model import ModelAPIError
from bridge.core.router import Router
from bridge.core.updates import Edit, Incoming, Notice, Reply, from_update
from bridge.handlers.base import HandlerDeps
from bridge.handlers.calorie import render
from bridge.handlers.calorie.estimate import ClarifyTopic
from bridge.handlers.calorie.handler import CalorieHandler
from bridge.handlers.calorie.photos import RejectReason
from bridge.storage.calorie_repo import CalorieRepository
from bridge.storage.core_repo import CoreRepository
from tests.fakes import (
    ALICE,
    BOB,
    GROUP_A,
    FakeTelegram,
    ScriptedModel,
    callback_update,
    group,
    make_config,
    make_update,
)
from tests.fakes import REGISTRY as TEST_REGISTRY
from tests.test_calorie_photos import jpeg

WIB = ZoneInfo("Asia/Jakarta")
NOON_WIB = datetime(2026, 12, 20, 12, 0, tzinfo=WIB)
NOON_UTC = NOON_WIB.astimezone(UTC)


def item(name: str = "nasi goreng", portion_g: float = 300, kcal: float = 520) -> dict[str, Any]:
    return {
        "name": name,
        "portion_g": portion_g,
        "kcal": kcal,
        "protein_g": 12,
        "carbs_g": 70,
        "fat_g": 20,
    }


def meal_payload(*items: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    chosen = list(items) or [item()]
    return {
        "intent": "log_meal",
        "items": chosen,
        "total_kcal": sum(i["kcal"] for i in chosen),
        "confidence": 0.8,
        "assumptions": ["1 piring = 300 g, digoreng dengan 1 sdm minyak"],
        "clarifying_question": None,
    } | overrides


@dataclass
class Clock:
    now: datetime = NOON_UTC

    def __call__(self) -> datetime:
        return self.now


@dataclass
class Env:
    handler: CalorieHandler
    model: ScriptedModel
    tg: FakeTelegram
    clock: Clock
    db: Path
    _repo: CalorieRepository | None = field(default=None)

    @property
    def repo(self) -> CalorieRepository:
        if self._repo is None:
            self._repo = CalorieRepository.open(self.db)
        return self._repo


def cal_group(**extra: Any) -> dict[str, Any]:
    opts: dict[str, Any] = {"db": "cal.db", "tz": "Asia/Jakarta", "allowed_users": [ALICE, BOB]}
    return group("cal", GROUP_A, "calorie", **(opts | extra))


def build_env(tmp_path: Path, *responses: Any, **extra: Any) -> Env:
    config = make_config(tmp_path, [cal_group(**extra)])
    model = ScriptedModel(*responses)
    tg = FakeTelegram()
    tg.files = {f"mid{i}": jpeg() for i in range(1, 30)}
    clock = Clock()
    deps = HandlerDeps(config.groups[0], config, model, tmp_path, tg, tg.bot_username)
    return Env(CalorieHandler(deps, now=clock), model, tg, clock, tmp_path / "cal.db")


@pytest.fixture
def make_env(tmp_path: Path) -> Callable[..., Env]:
    return lambda *responses, **extra: build_env(tmp_path, *responses, **extra)


def photo(
    update_id: int, *, user_id: int = ALICE, caption: str | None = None, at: datetime = NOON_WIB
) -> Incoming:
    inc = from_update(
        make_update(
            update_id,
            user_id=user_id,
            text=None,
            photo=True,
            caption=caption,
            date=int(at.timestamp()),
        )
    )
    assert inc is not None
    return inc


def press(update_id: int, data: str, *, user_id: int = ALICE, message_id: int = 500) -> Incoming:
    inc = from_update(callback_update(update_id, user_id=user_id, data=data, message_id=message_id))
    assert inc is not None
    return inc


def only_reply(out: Any, *, sent_as: int = 500) -> Reply:
    """The single reply, delivered as the bridge would: a meal reply learns its message id."""
    [reply] = out
    assert isinstance(reply, Reply)
    if reply.on_sent is not None:
        reply.on_sent(sent_as)
    return reply


# --- #18: save, reply, buttons ---


async def test_photo_becomes_pending_meal_with_rendered_reply(make_env: Callable[..., Env]) -> None:
    env = make_env(meal_payload(item(), item("telur ceplok", 50, 90)))
    reply = only_reply(await env.handler.handle_message(photo(1, caption="1 piring")))
    assert reply.reply_to_message_id == 10
    assert reply.text.splitlines() == [
        render.pending_header(30),
        "• nasi goreng — 300 g — 520 kkal",
        "• telur ceplok — 50 g — 90 kkal",
        "Total: 610 kkal",
        "Protein 24 g · Karbo 140 g · Lemak 40 g",
        "Asumsi:",
        "- 1 piring = 300 g, digoreng dengan 1 sdm minyak",
        "Hari ini: 610 / 2.000 kkal (sisa 1.390 kkal)",
    ]
    assert [b.label for b in reply.buttons] == ["Simpan", "Koreksi", "Batal"]
    meal = env.repo.meal_by_source(GROUP_A, 10)
    assert meal is not None
    assert (meal.status, meal.photo_file_id, len(meal.items)) == ("pending", "mid1", 2)
    assert reply.buttons[0].data == f"cal:s:{meal.id}"
    assert reply.on_sent is not None
    reply.on_sent(777)
    assert (m := env.repo.meal(meal.id)) is not None
    assert m.bot_message_id == 777


async def test_two_users_get_separate_daily_totals(make_env: Callable[..., Env]) -> None:
    env = make_env(
        meal_payload(item(kcal=500)), meal_payload(item(kcal=300)), meal_payload(item(kcal=200))
    )
    only_reply(await env.handler.handle_message(photo(1, user_id=ALICE)))
    bob = only_reply(await env.handler.handle_message(photo(2, user_id=BOB)))
    alice = only_reply(await env.handler.handle_message(photo(3, user_id=ALICE)))
    assert bob.text.endswith("Hari ini: 300 / 2.000 kkal (sisa 1.700 kkal)")
    assert alice.text.endswith("Hari ini: 700 / 2.000 kkal (sisa 1.300 kkal)")


async def test_day_total_follows_user_time_zone_at_0030_wib(make_env: Callable[..., Env]) -> None:
    env = make_env(meal_payload(item(kcal=500)), meal_payload(item(kcal=300)))
    late = datetime(2026, 12, 20, 23, 0, tzinfo=WIB)
    after_midnight = datetime(2026, 12, 21, 0, 30, tzinfo=WIB)  # still 20 Dec in UTC
    await env.handler.handle_message(photo(1, at=late))
    reply = only_reply(await env.handler.handle_message(photo(2, at=after_midnight)))
    assert reply.text.endswith("Hari ini: 300 / 2.000 kkal (sisa 1.700 kkal)")


async def test_button_from_another_user_is_rejected(make_env: Callable[..., Env]) -> None:
    env = make_env(meal_payload())
    reply = only_reply(await env.handler.handle_message(photo(1, user_id=ALICE)))
    out = await env.handler.handle_callback(press(2, reply.buttons[0].data, user_id=BOB))
    assert out == [Notice(render.NOT_OWNER_TEXT)]
    meal = env.repo.meal_by_source(GROUP_A, 10)
    assert meal is not None
    assert meal.status == "pending"


async def test_save_confirms_and_edits_away_the_buttons(make_env: Callable[..., Env]) -> None:
    env = make_env(meal_payload())
    reply = only_reply(await env.handler.handle_message(photo(1)))
    out = await env.handler.handle_callback(press(2, reply.buttons[0].data))
    notice, edit = out
    assert notice == Notice(render.SAVED_NOTICE)
    assert isinstance(edit, Edit)
    assert edit.message_id == 500
    assert edit.text.startswith(render.SAVED_HEADER + "\n• nasi goreng")
    meal = env.repo.meal_by_source(GROUP_A, 10)
    assert meal is not None
    assert meal.status == "confirmed"
    # A second press (a stale client) changes nothing and refreshes the message again.
    again = await env.handler.handle_callback(press(3, reply.buttons[2].data))
    assert again[0] == Notice(render.ALREADY_DONE_TEXT)
    assert isinstance(again[1], Edit)
    assert (m := env.repo.meal(meal.id)) is not None
    assert m.status == "confirmed"


@pytest.mark.parametrize(
    ("button", "notice", "text"),
    [
        (1, render.CORRECT_NOTICE, render.CORRECT_TEXT),
        (2, render.CANCELLED_NOTICE, render.CANCELLED_TEXT),
    ],
)
async def test_correct_and_cancel_soft_delete(
    make_env: Callable[..., Env], button: int, notice: str, text: str
) -> None:
    env = make_env(meal_payload(item(kcal=500)), meal_payload(item(kcal=200)))
    first = only_reply(await env.handler.handle_message(photo(1)))
    out = await env.handler.handle_callback(press(2, first.buttons[button].data))
    assert out == [Notice(notice), Edit(500, text)]
    meal = env.repo.meal_by_source(GROUP_A, 10)
    assert meal is not None
    assert meal.status == "deleted"
    second = only_reply(await env.handler.handle_message(photo(3)))
    assert second.text.endswith("Hari ini: 200 / 2.000 kkal (sisa 1.800 kkal)")


@pytest.mark.parametrize("data", ["yes", "cal:x:1", "cal:s:abc", "cal:s:999", None])
async def test_unknown_button_gets_a_notice(make_env: Callable[..., Env], data: str | None) -> None:
    env = make_env()
    inc = press(1, "x")
    out = await env.handler.handle_callback(replace(inc, callback_data=data))
    assert out == [Notice(render.UNKNOWN_BUTTON_TEXT)]


async def test_stale_pending_meals_are_auto_confirmed(make_env: Callable[..., Env]) -> None:
    env = make_env(meal_payload(), meal_payload(), calorie={"auto_confirm_after_min": 5})
    only_reply(await env.handler.handle_message(photo(1)), sent_as=601)
    await env.handler.handle_message(photo(2))  # its reply never went out
    [job] = env.handler.scheduled_jobs()
    assert job.every == timedelta(minutes=1)
    env.clock.now += timedelta(minutes=4)
    assert await job.run() == []
    env.clock.now += timedelta(minutes=2)
    [edit] = await job.run()
    assert isinstance(edit, Edit)
    assert edit.message_id == 601
    assert edit.text.startswith(render.AUTO_SAVED_HEADER)
    # The unseen meal is dropped, not saved, and stays out of the day total.
    assert edit.text.endswith("Hari ini: 520 / 2.000 kkal (sisa 1.480 kkal)")
    seen = env.repo.meal_by_source(GROUP_A, 10)
    unseen = env.repo.meal_by_source(GROUP_A, 20)
    assert seen is not None
    assert unseen is not None
    assert (seen.status, unseen.status) == ("confirmed", "deleted")
    assert await job.run() == []


async def test_auto_confirm_failure_leaves_the_meal_pending(
    make_env: Callable[..., Env], monkeypatch: pytest.MonkeyPatch
) -> None:
    env = make_env(meal_payload(), meal_payload(), calorie={"auto_confirm_after_min": 5})
    only_reply(await env.handler.handle_message(photo(1)), sent_as=601)
    only_reply(await env.handler.handle_message(photo(2)), sent_as=602)
    broken = env.repo.meal_by_source(GROUP_A, 10)
    assert broken is not None
    real = env.handler._final_edit

    def fail_first(message_id: int, meal: Any, header: str = render.SAVED_HEADER) -> Edit:
        if meal.id == broken.id:
            raise LookupError("boom")
        return real(message_id, meal, header)

    monkeypatch.setattr(env.handler, "_final_edit", fail_first)
    env.clock.now += timedelta(minutes=6)
    [edit] = await env.handler.auto_confirm()
    # The failed meal keeps its buttons and stays pending, the next one is still saved.
    assert isinstance(edit, Edit)
    assert edit.message_id == 602
    assert (m := env.repo.meal(broken.id)) is not None
    assert m.status == "pending"
    monkeypatch.undo()
    [retry] = await env.handler.auto_confirm()
    assert isinstance(retry, Edit)
    assert retry.message_id == 601


async def test_button_on_another_message_is_rejected(make_env: Callable[..., Env]) -> None:
    env = make_env(meal_payload())
    reply = only_reply(await env.handler.handle_message(photo(1)), sent_as=500)
    out = await env.handler.handle_callback(press(2, reply.buttons[0].data, message_id=501))
    assert out == [Notice(render.UNKNOWN_BUTTON_TEXT)]
    assert (m := env.repo.meal_by_source(GROUP_A, 10)) is not None
    assert m.status == "pending"


async def test_second_press_after_correct_keeps_the_correction_text(
    make_env: Callable[..., Env],
) -> None:
    env = make_env(meal_payload())
    reply = only_reply(await env.handler.handle_message(photo(1)))
    first = await env.handler.handle_callback(press(2, reply.buttons[1].data))
    assert first == [Notice(render.CORRECT_NOTICE), Edit(500, render.CORRECT_TEXT)]
    again = await env.handler.handle_callback(press(3, reply.buttons[1].data))
    assert again == [Notice(render.ALREADY_DONE_TEXT), Edit(500, render.CORRECT_TEXT)]


async def test_pending_header_shows_configured_timeout(make_env: Callable[..., Env]) -> None:
    env = make_env(meal_payload(), calorie={"auto_confirm_after_min": 10})
    reply = only_reply(await env.handler.handle_message(photo(1)))
    assert reply.text.startswith(render.pending_header(10))


async def test_low_confidence_asks_and_stores_nothing(make_env: Callable[..., Env]) -> None:
    env = make_env(meal_payload(confidence=0.2, clarifying_question="portion_size"))
    reply = only_reply(await env.handler.handle_message(photo(1)))
    assert reply == Reply(render.CLARIFY_TEXT[ClarifyTopic.PORTION_SIZE], 10)
    assert env.repo.meal_by_source(GROUP_A, 10) is None


async def test_confidence_threshold_is_configurable(make_env: Callable[..., Env]) -> None:
    env = make_env(meal_payload(confidence=0.2), calorie={"min_confidence": 0.1})
    reply = only_reply(await env.handler.handle_message(photo(1)))
    assert reply.buttons


async def test_non_image_file_is_rejected_with_a_clear_reply(make_env: Callable[..., Env]) -> None:
    env = make_env()
    doc = {"file_id": "d1", "mime_type": "application/pdf", "file_size": 100}
    inc = from_update(make_update(1, text=None, document=doc))
    assert inc is not None
    reply = only_reply(await env.handler.handle_message(inc))
    assert reply == Reply(render.PHOTO_TEXT["not_image"], 10)
    assert env.model.calls == []


async def test_oversized_photo_is_rejected_with_a_clear_reply(
    make_env: Callable[..., Env],
) -> None:
    env = make_env()
    env.tg.files["mid1"] = b"x" * (11 * 1024 * 1024)
    reply = only_reply(await env.handler.handle_message(photo(1)))
    assert reply == Reply(render.PHOTO_TEXT["too_large"], 10)
    assert env.model.calls == []


async def test_model_failure_gets_a_fixed_reply(make_env: Callable[..., Env]) -> None:
    env = make_env(ModelAPIError("down"))
    reply = only_reply(await env.handler.handle_message(photo(1)))
    assert reply == Reply(render.ESTIMATE_FAILED_TEXT, 10)


async def test_replayed_message_reuses_the_stored_meal(make_env: Callable[..., Env]) -> None:
    env = make_env(meal_payload())
    first = only_reply(await env.handler.handle_message(photo(1)))
    again = only_reply(await env.handler.handle_message(photo(1)))
    assert again.text == first.text
    assert len(env.model.calls) == 1


async def test_replay_of_a_handled_meal_has_no_buttons(make_env: Callable[..., Env]) -> None:
    env = make_env(meal_payload())
    first = only_reply(await env.handler.handle_message(photo(1)))
    await env.handler.handle_callback(press(2, first.buttons[0].data))
    again = only_reply(await env.handler.handle_message(photo(1)))
    assert again.buttons == ()
    assert again.text.startswith(render.SAVED_HEADER)


async def test_model_comes_from_group_config(make_env: Callable[..., Env]) -> None:
    env = make_env(meal_payload(), model="claude-haiku-5-5")
    await env.handler.handle_message(photo(1))
    assert env.model.calls[0].model == "claude-haiku-5-5"


async def test_one_model_call_per_message(make_env: Callable[..., Env]) -> None:
    env = make_env(meal_payload(), meal_payload(confidence=0.1), {"intent": "out_of_scope"})
    for i in (1, 2, 3):
        await env.handler.handle_message(photo(i))
    assert len(env.model.calls) == 3


# --- #19: text logging ---


def text(update_id: int, body: str | None) -> Incoming:
    inc = from_update(make_update(update_id, text=body, date=int(NOON_WIB.timestamp())))
    assert inc is not None
    return inc


async def test_text_meal_gives_items_with_grams_and_kcal(make_env: Callable[..., Env]) -> None:
    env = make_env(
        meal_payload(
            item("nasi goreng", 300, 520),
            item("telur ceplok", 50, 90),
            assumptions=["1 piring nasi goreng = 300 g", "1 telur ceplok = 50 g, 1 sdt minyak"],
        )
    )
    reply = only_reply(
        await env.handler.handle_message(text(1, "nasi goreng 1 piring, telur ceplok 1"))
    )
    [call] = env.model.calls
    assert call.images == ()
    assert "<user_text>\nnasi goreng 1 piring, telur ceplok 1\n</user_text>" in call.prompt
    assert call.schema is env.handler._schema
    lines = reply.text.splitlines()
    assert lines[1:3] == ["• nasi goreng — 300 g — 520 kkal", "• telur ceplok — 50 g — 90 kkal"]
    assert "- 1 piring nasi goreng = 300 g" in lines
    assert [b.label for b in reply.buttons] == ["Simpan", "Koreksi", "Batal"]
    meal = env.repo.meal_by_source(GROUP_A, 10)
    assert meal is not None
    assert (len(meal.items), meal.photo_file_id, meal.status) == (2, None, "pending")


async def test_text_and_photo_share_prompt_and_schema(make_env: Callable[..., Env]) -> None:
    env = make_env(meal_payload(), meal_payload())
    await env.handler.handle_message(text(1, "soto 1 mangkuk"))
    await env.handler.handle_message(photo(2, caption="soto 1 mangkuk"))
    by_text, by_photo = env.model.calls
    assert by_text.schema is by_photo.schema
    assert by_text.system == by_photo.system
    assert "1 centong nasi = 100 g" in by_text.system
    assert len(by_photo.images) == 1


async def test_text_meal_buttons_work_like_photo(make_env: Callable[..., Env]) -> None:
    env = make_env(meal_payload())
    reply = only_reply(await env.handler.handle_message(text(1, "bakso 1 mangkuk")))
    out = await env.handler.handle_callback(press(2, reply.buttons[0].data))
    assert out[0] == Notice(render.SAVED_NOTICE)


@pytest.mark.parametrize("body", [None, "   "])
async def test_empty_message_is_ignored(make_env: Callable[..., Env], body: str | None) -> None:
    env = make_env()
    assert await env.handler.handle_message(text(1, body)) == []
    assert env.model.calls == []


async def test_command_gets_fixed_reply_without_model_call(make_env: Callable[..., Env]) -> None:
    env = make_env()
    assert await env.handler.handle_message(text(1, "/start@family_bot")) == [
        Reply(render.OUT_OF_SCOPE_TEXT, 10)
    ]
    assert env.model.calls == []


def test_db_is_required(tmp_path: Path) -> None:
    config = make_config(tmp_path, [group("cal", GROUP_A, "calorie")])
    deps = HandlerDeps(config.groups[0], config, ScriptedModel(), tmp_path, FakeTelegram())
    with pytest.raises(ConfigError, match="db"):
        CalorieHandler(deps)


# --- through the bridge ---


async def test_bridge_flow_with_album_and_buttons(
    tmp_path: Path, core_repo: CoreRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bridge_mod, "ALBUM_WINDOW_S", 0.05)
    config = make_config(tmp_path, [cal_group()])
    model = ScriptedModel(meal_payload())
    tg = FakeTelegram()
    tg.files = {"mid1": jpeg(), "mid2": jpeg()}
    router = Router.build(config, TEST_REGISTRY, model, core_repo, tmp_path, files=tg)
    bridge = Bridge(tg, router, core_repo, config)

    async def feed(*updates: Any) -> None:
        await bridge.receive(list(updates), updates[-1].update_id + 1)
        await asyncio.wait_for(bridge.join(), timeout=2)

    parts = [
        make_update(
            i, text=None, photo=True, media_group_id="alb", caption="2 piring" if i == 1 else None
        )
        for i in (1, 2)
    ]
    await feed(*parts)
    [call] = model.calls
    assert len(call.images) == 2
    [reply] = tg.replies
    assert reply.buttons
    sent_id = 1001  # FakeTelegram numbers sent messages from 1001
    await feed(callback_update(3, user_id=BOB, data=reply.buttons[0].data, message_id=sent_id))
    assert tg.notices == [render.NOT_OWNER_TEXT]
    assert tg.edits == []
    await feed(callback_update(4, data=reply.buttons[0].data, message_id=sent_id))
    assert tg.notices[-1] == render.SAVED_NOTICE
    [(chat, message_id, text)] = tg.edits
    assert (chat, message_id) == (GROUP_A, sent_id)
    assert text.startswith(render.SAVED_HEADER)
    repo = CalorieRepository.open(tmp_path / "cal.db")
    meal = repo.meal_by_source(GROUP_A, 10)
    assert meal is not None
    assert (meal.status, meal.bot_message_id) == ("confirmed", sent_id)
    await bridge.drain(1)


def test_every_photo_rejection_has_a_reply() -> None:
    assert set(render.PHOTO_TEXT) == set(get_args(RejectReason))


async def test_replay_revives_a_meal_dropped_as_unseen(make_env: Callable[..., Env]) -> None:
    env = make_env(meal_payload(), calorie={"auto_confirm_after_min": 5})
    await env.handler.handle_message(photo(1))  # crash: the reply never went out
    env.clock.now += timedelta(minutes=6)
    assert await env.handler.auto_confirm() == []  # dropped as unseen
    assert (m := env.repo.meal_by_source(GROUP_A, 10)) is not None
    assert m.status == "deleted"
    again = only_reply(await env.handler.handle_message(photo(1)))
    assert again.text.startswith(render.pending_header(5))
    assert [b.label for b in again.buttons] == ["Simpan", "Koreksi", "Batal"]
    assert len(env.model.calls) == 1
    # Fresh again: the auto-confirm window starts from the replay, not the first save.
    env.clock.now += timedelta(minutes=4)
    assert await env.handler.auto_confirm() == []
    out = await env.handler.handle_callback(press(2, again.buttons[0].data))
    assert out[0] == Notice(render.SAVED_NOTICE)


async def test_press_after_a_failed_cancel_edit_removes_the_buttons(
    make_env: Callable[..., Env],
) -> None:
    env = make_env(meal_payload())
    reply = only_reply(await env.handler.handle_message(photo(1)))
    await env.handler.handle_callback(press(2, reply.buttons[2].data))  # its edit got lost
    again = await env.handler.handle_callback(press(3, reply.buttons[0].data))
    assert again == [Notice(render.ALREADY_DONE_TEXT), Edit(500, render.CANCELLED_TEXT)]


async def test_auto_confirm_leaves_meals_of_a_migrated_chat_alone(
    make_env: Callable[..., Env],
) -> None:
    env = make_env(meal_payload(), meal_payload(), calorie={"auto_confirm_after_min": 5})
    only_reply(await env.handler.handle_message(photo(1)), sent_as=601)
    old_chat = from_update(make_update(2, chat_id=GROUP_A - 1, text=None, photo=True))
    assert old_chat is not None
    only_reply(await env.handler.handle_message(old_chat), sent_as=602)
    env.clock.now += timedelta(minutes=6)
    [edit] = await env.handler.auto_confirm()
    assert isinstance(edit, Edit)
    assert edit.message_id == 601
    assert (m := env.repo.meal_by_source(GROUP_A - 1, 20)) is not None
    assert m.status == "pending"
