"""core.db access: Telegram polling offset and processed update ids."""

import logging
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from bridge.storage.db import MIGRATIONS_DIR, open_db

CORE_MIGRATIONS = MIGRATIONS_DIR / "core"
CORE_DB = "core.db"

log = logging.getLogger(__name__)


class CoreRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        # The inbox holds message text: zero it on delete instead of leaving it in free pages.
        self._conn.execute("PRAGMA secure_delete=ON")

    @classmethod
    def open(cls, data_dir: Path) -> "CoreRepository":
        return cls(open_db(data_dir / CORE_DB, CORE_MIGRATIONS))

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def _tx(self) -> Iterator[None]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    def stash(self, updates: Sequence[tuple[int, str]], next_offset: int) -> list[int]:
        """Store new updates and advance the offset atomically; returns ids that were new."""
        fresh: list[int] = []
        with self._tx():
            for update_id, payload in updates:
                if self.is_processed(update_id):
                    continue
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO inbox (update_id, payload) VALUES (?, ?)",
                    (update_id, payload),
                )
                if cur.rowcount == 1:
                    fresh.append(update_id)
            self.set_offset(next_offset)
        return fresh

    def pending(self) -> list[tuple[int, str]]:
        rows = self._conn.execute(
            "SELECT update_id, payload FROM inbox WHERE failed_at IS NULL ORDER BY update_id"
        )
        return [(int(r[0]), str(r[1])) for r in rows]

    def dead_letter(self, update_id: int) -> None:
        """Keep the row but stop replaying it."""
        self._conn.execute(
            "UPDATE inbox SET failed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"
            " WHERE update_id = ?",
            (update_id,),
        )

    def dead_letters(self) -> list[int]:
        rows = self._conn.execute(
            "SELECT update_id FROM inbox WHERE failed_at IS NOT NULL ORDER BY update_id"
        )
        return [int(r[0]) for r in rows]

    def complete(self, update_id: int) -> bool:
        """Move the update from inbox to processed_updates; False when it was already done."""
        return self.complete_many([update_id]) == 1

    def complete_many(self, update_ids: Sequence[int]) -> int:
        """Complete several updates in one transaction; returns how many were not done before.

        An album is completed as a whole: a crash between parts must not replay the rest.
        """
        with self._tx():
            fresh = 0
            for update_id in update_ids:
                self._conn.execute("DELETE FROM inbox WHERE update_id = ?", (update_id,))
                fresh += self.mark_processed(update_id)
        self._checkpoint()
        return fresh

    def _checkpoint(self) -> None:
        # The WAL still holds the inserted text until it is copied back and truncated.
        busy, _, _ = self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if busy:
            log.warning("storage.checkpoint_busy")

    def get_offset(self) -> int | None:
        row = self._conn.execute("SELECT next_offset FROM poll_state WHERE id = 1").fetchone()
        return None if row is None else int(row[0])

    def set_offset(self, next_offset: int) -> None:
        self._conn.execute(
            "INSERT INTO poll_state (id, next_offset) VALUES (1, ?)"
            " ON CONFLICT(id) DO UPDATE SET next_offset = excluded.next_offset",
            (next_offset,),
        )

    def is_processed(self, update_id: int) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM processed_updates WHERE update_id = ?", (update_id,)
        ).fetchone()
        return row is not None

    def mark_processed(self, update_id: int) -> bool:
        """Record the update; False when it was already recorded."""
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO processed_updates (update_id) VALUES (?)", (update_id,)
        )
        return cur.rowcount == 1

    def prune_processed(self, keep_days: int) -> int:
        """Drop handled ids and dead letters older than keep_days; returns rows removed."""
        cutoff = (f"-{keep_days} days",)
        with self._tx():
            handled = self._conn.execute(
                "DELETE FROM processed_updates WHERE processed_at < strftime('%Y-%m-%dT%H:%M:%fZ',"
                " 'now', ?)",
                cutoff,
            ).rowcount
            # Dead letters still hold message text; they get the same retention as handled rows.
            dead = self._conn.execute(
                "DELETE FROM inbox WHERE failed_at < strftime('%Y-%m-%dT%H:%M:%fZ', 'now', ?)",
                cutoff,
            ).rowcount
        self._checkpoint()
        return handled + dead

    def add_migrated_chat(self, new_chat_id: int, old_chat_id: int) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO migrated_chats (new_chat_id, old_chat_id) VALUES (?, ?)",
            (new_chat_id, old_chat_id),
        )

    def migrated_chats(self) -> set[int]:
        return {int(r[0]) for r in self._conn.execute("SELECT new_chat_id FROM migrated_chats")}

    def model_calls(self, group: str, day: str) -> int:
        row = self._conn.execute(
            "SELECT calls FROM model_calls WHERE group_name = ? AND day = ?", (group, day)
        ).fetchone()
        return 0 if row is None else int(row[0])

    def add_model_call(self, group: str, day: str) -> int:
        row = self._conn.execute(
            "INSERT INTO model_calls (group_name, day, calls) VALUES (?, ?, 1)"
            " ON CONFLICT(group_name, day) DO UPDATE SET calls = calls + 1 RETURNING calls",
            (group, day),
        ).fetchone()
        return int(row[0])
