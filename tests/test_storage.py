import json
import re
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
    assert db.current_version(first) == len(db.discover(CORE_MIGRATIONS))
    before = _schema(first)
    versions = first.execute("SELECT version, applied_at FROM schema_version").fetchall()
    first.close()

    second = db.open_db(path, CORE_MIGRATIONS)
    assert _schema(second) == before
    assert second.execute("SELECT version, applied_at FROM schema_version").fetchall() == versions
    assert {"poll_state", "processed_updates", "schema_version", "inbox"} <= {n for n, _ in before}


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


_NEVER = re.compile(r"\b(DROP|RENAME)\b|\bALTER\s+TABLE\s+\w+\s+(?!ADD\s+COLUMN\b)", re.I)
# Constraints, triggers and data rewrites can break the previous release on this schema too, so a
# file may use them only with a `-- rollback-safe: <why>` line.
_NEEDS_WAIVER = re.compile(
    r"\b(UNIQUE|TRIGGER|CHECK|REFERENCES)\b|^\s*(UPDATE|DELETE|INSERT\s+OR\s+REPLACE)\b",
    re.I | re.M,
)
_WAIVER = re.compile(r"^--\s*rollback-safe:[ \t]*\S", re.M)


def _not_rollback_safe(text: str) -> list[str]:
    sql = re.sub(r"--[^\n]*", "", text)
    found = [m.group(0) for m in _NEVER.finditer(sql)]
    if not _WAIVER.search(text):
        found += [m.group(0).strip() for m in _NEEDS_WAIVER.finditer(sql)]
    return found


@pytest.mark.parametrize(
    "path",
    sorted(db.MIGRATIONS_DIR.glob("*/*.sql")),
    ids=lambda p: f"{p.parent.name}/{p.name}",
)
def test_migrations_are_additive(path: Path) -> None:
    # Rollback policy (README): the previous image must run on this schema, so nothing it reads
    # may be dropped or renamed, and nothing it writes may start failing.
    assert _not_rollback_safe(path.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE meals;",
        "ALTER TABLE meals RENAME TO m;",
        "ALTER TABLE meals DROP COLUMN x;",
        "-- rollback-safe: waived\nDROP INDEX i;",
        "CREATE UNIQUE INDEX i ON meals (chat_id);",
        "CREATE TRIGGER t AFTER INSERT ON meals BEGIN SELECT 1; END;",
        "ALTER TABLE meals ADD COLUMN x INTEGER CHECK (x > 0);",
        "ALTER TABLE meals ADD COLUMN u INTEGER REFERENCES users (telegram_id);",
        "UPDATE meals SET status = 'x';",
        "  delete from inbox;",
        "-- rollback-safe:\nUPDATE meals SET status = 'x';",
    ],
)
def test_rollback_check_rejects(sql: str) -> None:
    assert _not_rollback_safe(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE t (id INTEGER PRIMARY KEY);",
        "ALTER TABLE meals ADD COLUMN x TEXT;",
        "CREATE INDEX i ON meals (chat_id);",
        "-- a unique, checked comment does not count\nCREATE TABLE t (id INTEGER);",
        "-- rollback-safe: new table only\nCREATE TABLE t (id INTEGER CHECK (id > 0));",
        "-- rollback-safe: backfill of a new column\nUPDATE meals SET x = 1;",
    ],
)
def test_rollback_check_accepts(sql: str) -> None:
    assert _not_rollback_safe(sql) == []


def test_newer_schema_is_logged_and_left_alone(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    newer, older = tmp_path / "newer", tmp_path / "older"
    _write(newer, "0001_a.sql", "CREATE TABLE a (id INTEGER);")
    _write(newer, "0002_b.sql", "CREATE TABLE b (id INTEGER);")
    _write(older, "0001_a.sql", "CREATE TABLE a (id INTEGER);")
    path = tmp_path / "x.db"
    db.open_db(path, newer).close()

    conn = db.open_db(path, older)
    assert db.current_version(conn) == 2
    assert "b" in {n for n, _ in _schema(conn)}
    record = next(r for r in caplog.records if r.getMessage() == "schema.newer_than_code")
    assert record.levelname == "WARNING"
    assert (record.__dict__["version"], record.__dict__["known"]) == (2, 1)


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


def test_stash_is_atomic_and_skips_known(core_repo: CoreRepository) -> None:
    assert core_repo.stash([(1, "{}"), (2, "{}")], 3) == [1, 2]
    assert core_repo.complete(1)
    assert core_repo.stash([(1, "{}"), (2, "{}"), (3, "{}")], 4) == [3]
    assert [uid for uid, _ in core_repo.pending()] == [2, 3]
    assert core_repo.get_offset() == 4


def test_stash_rolls_back_on_error(
    core_repo: CoreRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(next_offset: int) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(core_repo, "set_offset", fail)
    with pytest.raises(sqlite3.OperationalError):
        core_repo.stash([(1, "{}")], 2)
    monkeypatch.undo()
    assert core_repo.pending() == []
    assert core_repo.get_offset() is None


def test_prune_processed(tmp_path: Path, core_repo: CoreRepository) -> None:
    core_repo.mark_processed(1)
    core_repo.mark_processed(2)
    other = db.connect(tmp_path / "core.db")
    other.execute(
        "UPDATE processed_updates SET processed_at = '2000-01-01T00:00:00Z' WHERE update_id = 1"
    )
    other.close()
    assert core_repo.prune_processed(keep_days=7) == 1
    assert not core_repo.is_processed(1)
    assert core_repo.is_processed(2)


def test_prune_removes_old_dead_letters(tmp_path: Path, core_repo: CoreRepository) -> None:
    core_repo.stash([(1, '{"text": "old-dead-zz"}'), (2, "{}"), (3, "{}")], 4)
    core_repo.dead_letter(1)
    core_repo.dead_letter(2)
    other = db.connect(tmp_path / "core.db")
    other.execute("UPDATE inbox SET failed_at = '2000-01-01T00:00:00Z' WHERE update_id = 1")
    other.close()
    assert core_repo.prune_processed(keep_days=7) == 1
    assert core_repo.dead_letters() == [2]
    assert [uid for uid, _ in core_repo.pending()] == [3]
    assert all(b"old-dead-zz" not in f.read_bytes() for f in tmp_path.glob("core.db*"))


def test_model_call_counter(core_repo: CoreRepository) -> None:
    assert core_repo.model_calls("g", "2026-12-20") == 0
    assert core_repo.add_model_call("g", "2026-12-20") == 1
    assert core_repo.add_model_call("g", "2026-12-20") == 2
    assert core_repo.model_calls("g", "2026-12-21") == 0


def test_completed_message_text_is_not_left_on_disk(tmp_path: Path) -> None:
    repo = CoreRepository.open(tmp_path)
    marker = "secret-meal-text-7f3a"
    repo.stash([(1, json.dumps({"text": marker}))], 2)
    assert repo.complete(1)
    files = [tmp_path / name for name in ("core.db", "core.db-wal")]
    assert all(marker.encode() not in f.read_bytes() for f in files if f.exists())
    assert repo._conn.execute("PRAGMA secure_delete").fetchone()[0] == 1
    repo.close()


def test_complete_many_is_all_or_nothing(core_repo: CoreRepository) -> None:
    core_repo.stash([(1, "{}"), (2, "{}"), (3, "{}")], 4)
    core_repo._conn.execute(
        "CREATE TEMP TRIGGER boom BEFORE INSERT ON processed_updates"
        " WHEN NEW.update_id = 2 BEGIN SELECT RAISE(ABORT, 'disk full'); END"
    )
    with pytest.raises(sqlite3.IntegrityError):
        core_repo.complete_many([1, 2, 3])
    assert [u for u, _ in core_repo.pending()] == [1, 2, 3]
    core_repo._conn.execute("DROP TRIGGER boom")
    assert core_repo.complete_many([1, 2, 3]) == 3
    assert core_repo.complete_many([3, 4]) == 1
    assert core_repo.pending() == []
