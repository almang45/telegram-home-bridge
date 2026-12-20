"""core.db access: Telegram polling offset and processed update ids."""

import sqlite3
from pathlib import Path

from bridge.storage.db import MIGRATIONS_DIR, open_db

CORE_MIGRATIONS = MIGRATIONS_DIR / "core"
CORE_DB = "core.db"


class CoreRepository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    @classmethod
    def open(cls, data_dir: Path) -> "CoreRepository":
        return cls(open_db(data_dir / CORE_DB, CORE_MIGRATIONS))

    def close(self) -> None:
        self._conn.close()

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
