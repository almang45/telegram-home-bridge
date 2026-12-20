"""Calorie handler database: users and their meals, one file per calorie group."""

import json
import sqlite3
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo

from bridge.storage.db import MIGRATIONS_DIR, open_db

CALORIE_MIGRATIONS = MIGRATIONS_DIR / "calorie"

MealStatus = Literal["pending", "confirmed", "deleted"]


class DuplicateMealError(Exception):
    """A meal for this source message already exists."""


@dataclass(frozen=True)
class User:
    telegram_id: int
    name: str | None
    daily_target_kcal: int
    tz: str


@dataclass(frozen=True)
class MealItem:
    name: str
    portion_g: float
    kcal: float
    protein_g: float
    carbs_g: float
    fat_g: float


@dataclass(frozen=True)
class NewMeal:
    telegram_id: int
    chat_id: int
    eaten_at: datetime
    items: tuple[MealItem, ...]
    assumptions: tuple[str, ...]
    total_kcal: float
    protein_g: float
    carbs_g: float
    fat_g: float
    confidence: float
    photo_file_id: str | None
    source_message_id: int


@dataclass(frozen=True)
class Meal(NewMeal):
    id: int
    status: MealStatus
    bot_message_id: int | None


@dataclass(frozen=True)
class Correction:
    """New values for a meal; the replaced ones go to its history."""

    items: tuple[MealItem, ...]
    assumptions: tuple[str, ...]
    total_kcal: float
    protein_g: float
    carbs_g: float
    fat_g: float
    confidence: float
    # The user's correction message, so a replay of it is recognised.
    by_message_id: int


@dataclass(frozen=True)
class Preset:
    name: str
    items: tuple[MealItem, ...]
    assumptions: tuple[str, ...]
    total_kcal: float
    protein_g: float
    carbs_g: float
    fat_g: float
    confidence: float


def _utc(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def local_day_bounds(day: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """[start, end) of a calendar day in tz, as aware datetimes."""
    start = datetime.combine(day, time.min, tzinfo=tz)
    return start, datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz)


class CalorieRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    @classmethod
    def open(cls, path: Path) -> "CalorieRepository":
        return cls(open_db(path, CALORIE_MIGRATIONS))

    def close(self) -> None:
        self._conn.close()

    def ensure_user(
        self, telegram_id: int, name: str | None, default_target_kcal: int, tz: str
    ) -> User:
        """The user's row, created with the configured defaults on first contact."""
        self._conn.execute(
            "INSERT OR IGNORE INTO users (telegram_id, name, daily_target_kcal, tz)"
            " VALUES (?, ?, ?, ?)",
            (telegram_id, name, default_target_kcal, tz),
        )
        user = self.user(telegram_id)
        if user is None:
            raise RuntimeError("user row missing after insert")
        return user

    def users(self) -> list[User]:
        rows = self._conn.execute(
            "SELECT telegram_id, name, daily_target_kcal, tz FROM users ORDER BY telegram_id"
        )
        return [User(int(r[0]), r[1], int(r[2]), str(r[3])) for r in rows]

    def recap_sent(self, day: date) -> bool:
        row = self._conn.execute("SELECT 1 FROM recaps WHERE day = ?", (day.isoformat(),))
        return row.fetchone() is not None

    def any_recap_sent(self) -> bool:
        return self._conn.execute("SELECT 1 FROM recaps LIMIT 1").fetchone() is not None

    def mark_recap_sent(self, day: date, now: datetime) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO recaps (day, sent_at) VALUES (?, ?)",
            (day.isoformat(), _utc(now)),
        )

    def user(self, telegram_id: int) -> User | None:
        row = self._conn.execute(
            "SELECT telegram_id, name, daily_target_kcal, tz FROM users WHERE telegram_id = ?",
            (telegram_id,),
        ).fetchone()
        return None if row is None else User(int(row[0]), row[1], int(row[2]), str(row[3]))

    def set_target(self, telegram_id: int, kcal: int) -> None:
        self._conn.execute(
            "UPDATE users SET daily_target_kcal = ? WHERE telegram_id = ?", (kcal, telegram_id)
        )

    def add_meal(self, meal: NewMeal, now: datetime, status: MealStatus = "pending") -> Meal:
        try:
            cur = self._conn.execute(
                "INSERT INTO meals (telegram_id, chat_id, eaten_at, items, assumptions, total_kcal,"
                " protein_g, carbs_g, fat_g, confidence, photo_file_id, source_message_id,"
                " created_at, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    meal.telegram_id,
                    meal.chat_id,
                    _utc(meal.eaten_at),
                    _items_json(meal.items),
                    json.dumps(list(meal.assumptions), ensure_ascii=False),
                    meal.total_kcal,
                    meal.protein_g,
                    meal.carbs_g,
                    meal.fat_g,
                    meal.confidence,
                    meal.photo_file_id,
                    meal.source_message_id,
                    _utc(now),
                    status,
                ),
            )
        except sqlite3.IntegrityError as exc:
            if "meals.chat_id, meals.source_message_id" in str(exc):
                raise DuplicateMealError(meal.source_message_id) from exc
            raise
        stored = self.meal(cur.lastrowid) if cur.lastrowid is not None else None
        if stored is None:
            raise RuntimeError("inserted meal not found")
        return stored

    def meal(self, meal_id: int) -> Meal | None:
        row = self._conn.execute(f"{_SELECT} WHERE id = ?", (meal_id,)).fetchone()
        return None if row is None else _meal(row)

    def meal_by_source(self, chat_id: int, source_message_id: int) -> Meal | None:
        row = self._conn.execute(
            f"{_SELECT} WHERE chat_id = ? AND source_message_id = ?", (chat_id, source_message_id)
        ).fetchone()
        return None if row is None else _meal(row)

    def meal_by_bot_message(self, chat_id: int, bot_message_id: int) -> Meal | None:
        row = self._conn.execute(
            f"{_SELECT} WHERE chat_id = ? AND bot_message_id = ?", (chat_id, bot_message_id)
        ).fetchone()
        return None if row is None else _meal(row)

    def latest_meal(self, telegram_id: int, chat_id: int) -> Meal | None:
        """The user's most recently logged meal in the chat that counts toward totals."""
        row = self._conn.execute(
            f"{_SELECT} WHERE telegram_id = ? AND chat_id = ? AND {_COUNTED}"
            " ORDER BY id DESC LIMIT 1",
            (telegram_id, chat_id, None),
        ).fetchone()
        return None if row is None else _meal(row)

    def undo_meal(self, meal: Meal, by_message_id: int) -> bool:
        """Delete a meal for an /undo message; False when its status changed meanwhile."""
        cur = self._conn.execute(
            "UPDATE meals SET status = 'deleted', undone_by_message_id = ?"
            " WHERE id = ? AND status = ?",
            (by_message_id, meal.id, meal.status),
        )
        return cur.rowcount == 1

    def meal_undone_by(self, chat_id: int, message_id: int) -> Meal | None:
        row = self._conn.execute(
            f"{_SELECT} WHERE chat_id = ? AND undone_by_message_id = ?", (chat_id, message_id)
        ).fetchone()
        return None if row is None else _meal(row)

    def correct_meal(self, meal_id: int, fix: Correction, now: datetime) -> Meal | None:
        """Apply a correction and save the meal; None when it was deleted meanwhile."""
        old = self.meal(meal_id)
        if old is None or old.status == "deleted":
            return None
        entry = {
            "corrected_at": _utc(now),
            "by_message_id": fix.by_message_id,
            "items": [asdict(i) for i in old.items],
            "assumptions": list(old.assumptions),
            "total_kcal": old.total_kcal,
            "protein_g": old.protein_g,
            "carbs_g": old.carbs_g,
            "fat_g": old.fat_g,
            "confidence": old.confidence,
        }
        cur = self._conn.execute(
            "UPDATE meals SET items = ?, assumptions = ?, total_kcal = ?, protein_g = ?,"
            " carbs_g = ?, fat_g = ?, confidence = ?, status = 'confirmed',"
            " history = json_insert(history, '$[#]', json(?)) WHERE id = ? AND status != 'deleted'",
            (
                _items_json(fix.items),
                json.dumps(list(fix.assumptions), ensure_ascii=False),
                fix.total_kcal,
                fix.protein_g,
                fix.carbs_g,
                fix.fat_g,
                fix.confidence,
                json.dumps(entry, ensure_ascii=False),
                meal_id,
            ),
        )
        return self.meal(meal_id) if cur.rowcount == 1 else None

    def corrected_by(self, meal_id: int, message_id: int) -> bool:
        """Whether the message already corrected the meal (a replay after a crash)."""
        row = self._conn.execute(
            "SELECT 1 FROM meals, json_each(meals.history) WHERE meals.id = ?"
            " AND json_extract(json_each.value, '$.by_message_id') = ?",
            (meal_id, message_id),
        ).fetchone()
        return row is not None

    def history(self, meal_id: int) -> list[dict[str, Any]]:
        row = self._conn.execute("SELECT history FROM meals WHERE id = ?", (meal_id,)).fetchone()
        if row is None:
            raise LookupError("meal not found")
        entries: list[dict[str, Any]] = json.loads(row[0])
        return entries

    def set_bot_message(self, meal_id: int, bot_message_id: int) -> None:
        self._conn.execute(
            "UPDATE meals SET bot_message_id = ? WHERE id = ?", (bot_message_id, meal_id)
        )

    def set_status(self, meal_id: int, status: MealStatus, *, expected: MealStatus) -> bool:
        """Move a meal from `expected` to `status`; False when it was not in `expected`."""
        cur = self._conn.execute(
            "UPDATE meals SET status = ? WHERE id = ? AND status = ?", (status, meal_id, expected)
        )
        return cur.rowcount == 1

    def stale_pending(self, created_before: datetime, chat_id: int) -> list[Meal]:
        """Pending meals of one chat created before the cutoff, oldest first."""
        rows = self._conn.execute(
            f"{_SELECT} WHERE status = 'pending' AND chat_id = ? AND created_at < ? ORDER BY id",
            (chat_id, _utc(created_before)),
        ).fetchall()
        return [_meal(r) for r in rows]

    def revive_unseen(self, meal_id: int, now: datetime) -> bool:
        """Make a meal dropped as unseen pending again, as if just created; False otherwise."""
        cur = self._conn.execute(
            "UPDATE meals SET status = 'pending', created_at = ?"
            " WHERE id = ? AND status = 'deleted' AND bot_message_id IS NULL",
            (_utc(now), meal_id),
        )
        return cur.rowcount == 1

    def day_total_kcal(
        self, telegram_id: int, day: date, tz: ZoneInfo, *, plus_meal: int | None = None
    ) -> float:
        """Meals eaten on `day` in the user's time zone that the user saw or kept.

        A pending meal counts once its reply is out; `plus_meal` counts one still being replied.
        """
        start, end = local_day_bounds(day, tz)
        row = self._conn.execute(
            f"{_SUM_KCAL} WHERE telegram_id = ? AND eaten_at >= ? AND eaten_at < ? AND {_COUNTED}",
            (telegram_id, _utc(start), _utc(end), plus_meal),
        ).fetchone()
        return float(row[0])

    def counted_meals(self, telegram_id: int, first: date, last: date, tz: ZoneInfo) -> list[Meal]:
        """Meals from local day `first` through `last` that count toward totals, oldest first."""
        start, _ = local_day_bounds(first, tz)
        _, end = local_day_bounds(last, tz)
        rows = self._conn.execute(
            f"{_SELECT} WHERE telegram_id = ? AND eaten_at >= ? AND eaten_at < ? AND {_COUNTED}"
            " ORDER BY eaten_at, id",
            (telegram_id, _utc(start), _utc(end), None),
        )
        return [_meal(r) for r in rows]

    def save_preset(self, telegram_id: int, name: str, meal: Meal, now: datetime) -> bool:
        """Store or overwrite the user's preset `name` from a meal; True when it replaced one."""
        replaced = self.preset(telegram_id, name) is not None
        self._conn.execute(
            "INSERT INTO presets (telegram_id, name, items, assumptions, total_kcal, protein_g,"
            " carbs_g, fat_g, confidence, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (telegram_id, name) DO UPDATE SET items = excluded.items,"
            " assumptions = excluded.assumptions, total_kcal = excluded.total_kcal,"
            " protein_g = excluded.protein_g, carbs_g = excluded.carbs_g, fat_g = excluded.fat_g,"
            " confidence = excluded.confidence, created_at = excluded.created_at",
            (
                telegram_id,
                name,
                _items_json(meal.items),
                json.dumps(list(meal.assumptions), ensure_ascii=False),
                meal.total_kcal,
                meal.protein_g,
                meal.carbs_g,
                meal.fat_g,
                meal.confidence,
                _utc(now),
            ),
        )
        return replaced

    def preset(self, telegram_id: int, name: str) -> Preset | None:
        row = self._conn.execute(
            f"{_SELECT_PRESET} WHERE telegram_id = ? AND name = ?", (telegram_id, name)
        ).fetchone()
        return None if row is None else _preset(row)

    def presets(self, telegram_id: int) -> list[Preset]:
        rows = self._conn.execute(
            f"{_SELECT_PRESET} WHERE telegram_id = ? ORDER BY name", (telegram_id,)
        )
        return [_preset(r) for r in rows]

    def delete_preset(self, telegram_id: int, name: str) -> bool:
        cur = self._conn.execute(
            "DELETE FROM presets WHERE telegram_id = ? AND name = ?", (telegram_id, name)
        )
        return cur.rowcount == 1


# Counted toward totals: kept, or pending with its reply out (or the one id passed, being replied).
_COUNTED = (
    "(status = 'confirmed' OR (status = 'pending' AND (bot_message_id IS NOT NULL OR id = ?)))"
)
_SUM_KCAL = "SELECT COALESCE(SUM(total_kcal), 0) FROM meals"
_SELECT_PRESET = (
    "SELECT name, items, assumptions, total_kcal, protein_g, carbs_g, fat_g, confidence"
    " FROM presets"
)
_SELECT = (
    "SELECT id, telegram_id, chat_id, eaten_at, items, assumptions, total_kcal, protein_g, carbs_g,"
    " fat_g, confidence, photo_file_id, source_message_id, bot_message_id, status FROM meals"
)


def _items_json(items: tuple[MealItem, ...]) -> str:
    return json.dumps([asdict(i) for i in items], ensure_ascii=False)


def _items(raw: str) -> tuple[MealItem, ...]:
    items: list[dict[str, Any]] = json.loads(raw)
    return tuple(MealItem(**i) for i in items)


def _preset(row: sqlite3.Row) -> Preset:
    return Preset(
        name=str(row["name"]),
        items=_items(row["items"]),
        assumptions=tuple(json.loads(row["assumptions"])),
        total_kcal=float(row["total_kcal"]),
        protein_g=float(row["protein_g"]),
        carbs_g=float(row["carbs_g"]),
        fat_g=float(row["fat_g"]),
        confidence=float(row["confidence"]),
    )


def _meal(row: sqlite3.Row) -> Meal:
    return Meal(
        id=int(row["id"]),
        telegram_id=int(row["telegram_id"]),
        chat_id=int(row["chat_id"]),
        eaten_at=datetime.fromisoformat(row["eaten_at"]),
        items=_items(row["items"]),
        assumptions=tuple(json.loads(row["assumptions"])),
        total_kcal=float(row["total_kcal"]),
        protein_g=float(row["protein_g"]),
        carbs_g=float(row["carbs_g"]),
        fat_g=float(row["fat_g"]),
        confidence=float(row["confidence"]),
        photo_file_id=row["photo_file_id"],
        source_message_id=int(row["source_message_id"]),
        bot_message_id=None if row["bot_message_id"] is None else int(row["bot_message_id"]),
        status=cast(MealStatus, row["status"]),
    )
