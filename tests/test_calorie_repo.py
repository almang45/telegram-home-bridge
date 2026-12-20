import sqlite3
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from bridge.storage.calorie_repo import (
    CalorieRepository,
    DuplicateMealError,
    Meal,
    MealItem,
    NewMeal,
)

WIB = ZoneInfo("Asia/Jakarta")
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


@pytest.fixture
def repo(tmp_path: Path) -> Iterator[CalorieRepository]:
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
    assert [m.id for m in repo.meals_between(1, day, day, WIB)] == [a.id]


def test_totals_are_per_user(repo: CalorieRepository) -> None:
    repo.ensure_user(2, "b", 1800, "Asia/Jakarta")
    seen(repo, meal(1, NOW, 400, user=1))
    seen(repo, meal(2, NOW, 250, user=2))
    day = NOW.astimezone(WIB).date()
    assert repo.day_total_kcal(1, day, WIB) == 400
    assert repo.day_total_kcal(2, day, WIB) == 250


def test_meals_between_spans_local_days(repo: CalorieRepository) -> None:
    repo.add_meal(meal(1, datetime(2026, 12, 19, 23, 0, tzinfo=WIB)), NOW)
    repo.add_meal(meal(2, datetime(2026, 12, 20, 8, 0, tzinfo=WIB)), NOW)
    repo.add_meal(meal(3, datetime(2026, 12, 22, 0, 0, tzinfo=WIB)), NOW)
    got = repo.meals_between(1, date(2026, 12, 20), date(2026, 12, 21), WIB)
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
