import sqlite3
from pathlib import Path

import pytest

from bridge.storage import db
from bridge.storage.core_repo import CORE_MIGRATIONS, CoreRepository


def _schema(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    rows = conn.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall()
    return [(r[0], r[1]) for r in rows]


def _write(directory: Path, name: str, sql: str) -> None:
    directory.mkdir(exist_ok=True)
    (directory / name).write_text(sql, encoding="utf-8")


def test_pragmas(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "x.db")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == db.BUSY_TIMEOUT_MS


def test_empty_db_gets_schema_and_restart_changes_nothing(tmp_path: Path) -> None:
    path = tmp_path / "core.db"
    first = db.open_db(path, CORE_MIGRATIONS)
    assert db.current_version(first) == 1
    before = _schema(first)
    versions = first.execute("SELECT version, applied_at FROM schema_version").fetchall()
    first.close()

    second = db.open_db(path, CORE_MIGRATIONS)
    assert _schema(second) == before
    assert second.execute("SELECT version, applied_at FROM schema_version").fetchall() == versions
    assert {"poll_state", "processed_updates", "schema_version"} <= {n for n, _ in before}


def test_failed_migration_rolls_back(tmp_path: Path) -> None:
    migrations = tmp_path / "m"
    _write(migrations, "0001_a.sql", "CREATE TABLE a (id INTEGER);")
    _write(migrations, "0002_b.sql", "CREATE TABLE b (id INTEGER);\nINSERT INTO nope VALUES (1);")
    path = tmp_path / "x.db"
    with pytest.raises(db.MigrationError, match=r"0002_b\.sql"):
        db.open_db(path, migrations)
    conn = db.connect(path)
    assert db.current_version(conn) == 1
    assert "b" not in {n for n, _ in _schema(conn)}


@pytest.mark.parametrize(
    "names",
    [["0001_a.sql", "0003_c.sql"], ["1_a.sql"], ["0002_a.sql"]],
)
def test_bad_migration_set_rejected(tmp_path: Path, names: list[str]) -> None:
    for name in names:
        _write(tmp_path / "m", name, "SELECT 1;")
    with pytest.raises(db.MigrationError):
        db.discover(tmp_path / "m")


def test_offset_roundtrip(core_repo: CoreRepository) -> None:
    assert core_repo.get_offset() is None
    core_repo.set_offset(10)
    core_repo.set_offset(11)
    assert core_repo.get_offset() == 11


def test_mark_processed_is_idempotent(core_repo: CoreRepository) -> None:
    assert not core_repo.is_processed(5)
    assert core_repo.mark_processed(5)
    assert not core_repo.mark_processed(5)
    assert core_repo.is_processed(5)


def test_state_survives_reopen(tmp_path: Path) -> None:
    repo = CoreRepository.open(tmp_path)
    repo.set_offset(42)
    repo.mark_processed(41)
    repo.close()
    reopened = CoreRepository.open(tmp_path)
    assert reopened.get_offset() == 42
    assert reopened.is_processed(41)
    reopened.close()
