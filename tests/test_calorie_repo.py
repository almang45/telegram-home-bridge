import sqlite3
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from bridge.storage.calorie_repo import (
    CALORIE_MIGRATIONS,
    CalorieRepository,
    Correction,
    DuplicateMealError,
    Meal,
    MealItem,
    NewMeal,
)
from bridge.storage.db import current_version, discover, open_db
from tests.next_release import prepare_schema

WIB = ZoneInfo("Asia/Jakarta")
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


@pytest.fixture
def repo(tmp_path: Path, schema: str) -> Iterator[CalorieRepository]:
    prepare_schema(tmp_path / "calorie.db", CALORIE_MIGRATIONS, schema)
    r = CalorieRepository.open(tmp_path / "calorie.db")
    r.ensure_user(1, "a", 2000, "Asia/Jakarta")
    yield r
    r.close()


def meal(
    source: int, eaten_at: datetime, kcal: float = 500, user: int = 1, chat: int = -5
) -> NewMeal:
    item = MealItem("nasi goreng", 300, kcal, 10, 60, 20)
    return NewMeal(
        user,
        chat,
        eaten_at,
        (item,),
        ("1 piring = 300 g",),
        kcal,
        10,
        60,
        20,
        0.8,
        "file-1",
        source,
    )


def test_user_created_once_with_defaults(repo: CalorieRepository) -> None:
    again = repo.ensure_user(1, "other", 1500, "UTC")
    assert (again.name, again.daily_target_kcal, again.tz) == ("a", 2000, "Asia/Jakarta")


def test_meal_round_trips(repo: CalorieRepository) -> None:
    stored = repo.add_meal(meal(10, NOW), NOW)
    assert stored.status == "pending"
    assert stored.items[0].name == "nasi goreng"
    assert stored.assumptions == ("1 piring = 300 g",)
    assert stored.eaten_at == NOW
    assert repo.meal_by_source(-5, 10) == stored
    repo.set_bot_message(stored.id, 99)
    assert (m := repo.meal(stored.id)) is not None
    assert m.bot_message_id == 99


def test_duplicate_source_message_rejected_by_db(repo: CalorieRepository) -> None:
    repo.add_meal(meal(10, NOW), NOW)
    with pytest.raises(DuplicateMealError):
        repo.add_meal(meal(10, NOW), NOW)
    # The constraint lives in the schema, not only in the repository.
    with pytest.raises(sqlite3.IntegrityError, match="source_message_id"):
        repo._conn.execute(
            "INSERT INTO meals (telegram_id, chat_id, eaten_at, items, total_kcal, protein_g,"
            " carbs_g, fat_g, confidence, source_message_id, created_at)"
            " VALUES (1, -5, 'x', '[]', 1, 0, 0, 0, 0.5, 10, 'x')"
        )


def test_same_message_id_in_another_chat_is_a_different_meal(repo: CalorieRepository) -> None:
    # Message ids restart per chat, e.g. in the supergroup a group migrated to.
    a = repo.add_meal(meal(10, NOW, chat=-5), NOW)
    b = repo.add_meal(meal(10, NOW, chat=-7), NOW)
    assert a.id != b.id
    assert repo.meal_by_source(-7, 10) == b
    assert repo.meal_by_source(-9, 10) is None


def seen(repo: CalorieRepository, new: NewMeal) -> Meal:
    """A meal whose reply reached the chat."""
    stored = repo.add_meal(new, NOW)
    repo.set_bot_message(stored.id, 900 + stored.id)
    return stored


def test_day_total_uses_user_time_zone_at_0030_wib(repo: CalorieRepository) -> None:
    # 00:30 WIB on 21 Dec is still 20 Dec in UTC.
    after_midnight = datetime(2026, 12, 21, 0, 30, tzinfo=WIB)
    before_midnight = datetime(2026, 12, 20, 23, 30, tzinfo=WIB)
    seen(repo, meal(1, after_midnight, 400))
    seen(repo, meal(2, before_midnight, 300))
    assert repo.day_total_kcal(1, date(2026, 12, 21), WIB) == 400
    assert repo.day_total_kcal(1, date(2026, 12, 20), WIB) == 300
    assert repo.day_total_kcal(1, date(2026, 12, 20), ZoneInfo("UTC")) == 700


def test_status_changes_and_deleted_meals_leave_totals(repo: CalorieRepository) -> None:
    a = repo.add_meal(meal(1, NOW, 400), NOW)
    b = repo.add_meal(meal(2, NOW, 300), NOW)
    assert repo.set_status(a.id, "confirmed", expected="pending")
    assert not repo.set_status(a.id, "deleted", expected="pending")
    assert repo.set_status(b.id, "deleted", expected="pending")
    day = NOW.astimezone(WIB).date()
    assert repo.day_total_kcal(1, day, WIB) == 400
    assert [m.id for m in repo.counted_meals(1, day, day, WIB)] == [a.id]


def test_totals_are_per_user(repo: CalorieRepository) -> None:
    repo.ensure_user(2, "b", 1800, "Asia/Jakarta")
    seen(repo, meal(1, NOW, 400, user=1))
    seen(repo, meal(2, NOW, 250, user=2))
    day = NOW.astimezone(WIB).date()
    assert repo.day_total_kcal(1, day, WIB) == 400
    assert repo.day_total_kcal(2, day, WIB) == 250


def test_counted_meals_span_local_days(repo: CalorieRepository) -> None:
    seen(repo, meal(1, datetime(2026, 12, 19, 23, 0, tzinfo=WIB)))
    seen(repo, meal(2, datetime(2026, 12, 20, 8, 0, tzinfo=WIB)))
    repo.add_meal(meal(4, datetime(2026, 12, 20, 9, 0, tzinfo=WIB)), NOW)  # reply never sent
    seen(repo, meal(3, datetime(2026, 12, 22, 0, 0, tzinfo=WIB)))
    got = repo.counted_meals(1, date(2026, 12, 20), date(2026, 12, 21), WIB)
    assert [m.source_message_id for m in got] == [2]


def test_naive_timestamps_rejected(repo: CalorieRepository) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        repo.add_meal(meal(1, datetime(2026, 12, 20, 12, 0)), NOW)


def test_stale_pending_lists_only_old_pending(repo: CalorieRepository) -> None:
    old = repo.add_meal(meal(1, NOW), NOW - timedelta(hours=1))
    done = repo.add_meal(meal(2, NOW), NOW - timedelta(hours=1))
    repo.set_status(done.id, "deleted", expected="pending")
    repo.add_meal(meal(3, NOW), NOW)
    repo.add_meal(meal(4, NOW, chat=-7), NOW - timedelta(hours=1))  # another chat
    assert [m.id for m in repo.stale_pending(NOW - timedelta(minutes=30), -5)] == [old.id]


def test_revive_unseen_only_touches_meals_dropped_unseen(repo: CalorieRepository) -> None:
    unseen = repo.add_meal(meal(1, NOW), NOW - timedelta(hours=1))
    cancelled = seen(repo, meal(2, NOW))
    for m in (unseen, cancelled):
        repo.set_status(m.id, "deleted", expected="pending")
    assert repo.revive_unseen(unseen.id, NOW)
    assert not repo.revive_unseen(cancelled.id, NOW)
    assert not repo.revive_unseen(unseen.id, NOW)  # already pending
    assert [m.id for m in repo.stale_pending(NOW - timedelta(minutes=30), -5)] == []


def test_day_total_skips_pending_meals_nobody_saw(repo: CalorieRepository) -> None:
    day = NOW.astimezone(WIB).date()
    unseen = repo.add_meal(meal(1, NOW, 400), NOW)
    seen(repo, meal(2, NOW, 300))
    kept = repo.add_meal(meal(3, NOW, 200), NOW)
    repo.set_status(kept.id, "confirmed", expected="pending")
    assert repo.day_total_kcal(1, day, WIB) == 500
    # The meal being replied to counts in its own reply before its message id is known.
    assert repo.day_total_kcal(1, day, WIB, plus_meal=unseen.id) == 900


def test_user_lookup(repo: CalorieRepository) -> None:
    assert repo.user(404) is None
    assert (u := repo.user(1)) is not None
    assert u.daily_target_kcal == 2000


def test_latest_meal_is_the_users_newest_counted_in_the_chat(repo: CalorieRepository) -> None:
    repo.ensure_user(2, "b", 1800, "Asia/Jakarta")
    a = seen(repo, meal(1, NOW))
    b = seen(repo, meal(2, NOW))
    repo.add_meal(meal(5, NOW), NOW)  # its reply never went out
    seen(repo, meal(3, NOW, user=2))
    seen(repo, meal(4, NOW, chat=-7))
    assert repo.latest_meal(1, -5) == repo.meal(b.id)
    assert repo.set_status(b.id, "deleted", expected="pending")
    assert repo.latest_meal(1, -5) == repo.meal(a.id)
    assert repo.latest_meal(3, -5) is None


def test_meal_by_bot_message_is_per_chat(repo: CalorieRepository) -> None:
    stored = repo.add_meal(meal(1, NOW), NOW)
    repo.set_bot_message(stored.id, 77)
    assert repo.meal_by_bot_message(-5, 77) == repo.meal(stored.id)
    assert repo.meal_by_bot_message(-7, 77) is None


def test_presets_are_unique_per_user_and_name(repo: CalorieRepository) -> None:
    repo.ensure_user(2, "b", 1800, "Asia/Jakarta")
    first = repo.add_meal(meal(1, NOW, 400), NOW)
    second = repo.add_meal(meal(2, NOW, 600), NOW)
    assert repo.save_preset(1, "pagi", first, NOW) is False
    assert repo.save_preset(1, "pagi", second, NOW) is True  # overwritten, not duplicated
    assert repo.save_preset(2, "pagi", first, NOW) is False
    assert [(p.name, p.total_kcal) for p in repo.presets(1)] == [("pagi", 600)]
    assert (p := repo.preset(2, "pagi")) is not None
    assert (p.total_kcal, p.items) == (400, first.items)
    with pytest.raises(sqlite3.IntegrityError):
        repo._conn.execute(
            "INSERT INTO presets (telegram_id, name, items, total_kcal, protein_g, carbs_g,"
            " fat_g, confidence, created_at) VALUES (1, 'pagi', '[]', 0, 0, 0, 0, 0, 'x')"
        )
    assert repo.delete_preset(1, "pagi")
    assert not repo.delete_preset(1, "pagi")
    assert repo.presets(1) == []
    assert repo.preset(2, "pagi") is not None


def test_target_is_stored_per_user(repo: CalorieRepository) -> None:
    repo.ensure_user(2, "b", 1800, "Asia/Jakarta")
    repo.set_target(1, 1600)
    assert (u := repo.user(1)) is not None
    assert u.daily_target_kcal == 1600
    assert (other := repo.user(2)) is not None
    assert other.daily_target_kcal == 1800


V020_ROWS = (
    "INSERT INTO users VALUES (1, 'a', 2100, 'Asia/Jakarta');"
    "INSERT INTO meals (telegram_id, chat_id, eaten_at, items, assumptions, total_kcal, protein_g,"
    " carbs_g, fat_g, confidence, photo_file_id, source_message_id, bot_message_id, status,"
    " created_at) VALUES (1, -5, '2026-12-20T05:00:00+00:00',"
    ' \'[{"name": "soto", "portion_g": 250, "kcal": 300, "protein_g": 15,'
    ' "carbs_g": 20, "fat_g": 12}]\', \'[]\', 300, 15, 20, 12, 0.8, NULL, 10, 900,'
    " 'confirmed', '2026-12-20T05:00:00+00:00');"
)


def v020_db(tmp_path: Path) -> Path:
    """A calorie.db as v0.2.0 left it: only migration 0001, with a user and a meal."""
    shipped = tmp_path / "v020"
    shipped.mkdir()
    (shipped / "0001_init.sql").write_text(
        (CALORIE_MIGRATIONS / "0001_init.sql").read_text(encoding="utf-8"), encoding="utf-8"
    )
    path = tmp_path / "old.db"
    conn = open_db(path, shipped)
    conn.executescript(V020_ROWS)
    assert current_version(conn) == 1
    conn.close()
    return path


def test_v020_database_upgrades_with_its_rows(tmp_path: Path) -> None:
    path = v020_db(tmp_path)
    repo = CalorieRepository.open(path)
    assert current_version(repo._conn) == len(discover(CALORIE_MIGRATIONS))
    assert (user := repo.user(1)) is not None
    assert user.daily_target_kcal == 2100
    old = repo.meal_by_source(-5, 10)
    assert old is not None
    assert (old.status, old.total_kcal, old.items[0].name) == ("confirmed", 300, "soto")
    assert repo.meal_by_bot_message(-5, 900) == old
    assert repo.day_total_kcal(1, date(2026, 12, 20), WIB) == 300
    # New tables and columns work on the upgraded file, and old meals can use them.
    assert repo.save_preset(1, "soto", old, NOW) is False
    assert [p.name for p in repo.presets(1)] == ["soto"]
    assert repo.history(old.id) == []
    fix = Correction(old.items, (), 200, 15, 20, 12, 0.9, by_message_id=11)
    assert (fixed := repo.correct_meal(old.id, fix, NOW)) is not None
    assert fixed.total_kcal == 200
    assert [e["total_kcal"] for e in repo.history(old.id)] == [300]
    assert not repo.recap_sent(date(2026, 12, 20))
    repo.mark_recap_sent(date(2026, 12, 20), NOW)
    repo.mark_recap_sent(date(2026, 12, 20), NOW)  # idempotent
    assert repo.recap_sent(date(2026, 12, 20))
    assert [u.telegram_id for u in repo.users()] == [1]
    assert repo.meal_undone_by(-5, 12) is None
    assert repo.undo_meal(old, 12)
    assert (undone := repo.meal_undone_by(-5, 12)) is not None
    assert (undone.id, undone.status) == (old.id, "deleted")
    repo.close()


def test_correction_keeps_old_values_and_skips_deleted_meals(repo: CalorieRepository) -> None:
    stored = repo.add_meal(meal(1, NOW, 500), NOW)
    fix = Correction(stored.items, ("a",), 250, 5, 30, 10, 0.9, by_message_id=42)
    fixed = repo.correct_meal(stored.id, fix, NOW)
    assert fixed is not None
    assert (fixed.id, fixed.total_kcal, fixed.status, fixed.assumptions) == (
        stored.id,
        250,
        "confirmed",
        ("a",),
    )
    [entry] = repo.history(stored.id)
    assert (entry["total_kcal"], entry["by_message_id"]) == (500, 42)
    assert repo.corrected_by(stored.id, 42)
    assert not repo.corrected_by(stored.id, 43)
    other = repo.add_meal(meal(2, NOW), NOW)
    assert repo.set_status(other.id, "deleted", expected="pending")
    assert repo.correct_meal(other.id, fix, NOW) is None
    assert repo.correct_meal(9999, fix, NOW) is None
    assert repo.history(other.id) == []
    with pytest.raises(LookupError):
        repo.history(9999)
