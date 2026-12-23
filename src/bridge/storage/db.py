"""SQLite connections and numbered SQL migrations tracked in schema_version."""

import logging
import re
import sqlite3
from pathlib import Path

log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
BUSY_TIMEOUT_MS = 5000
_MIGRATION_NAME = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")


class MigrationError(Exception):
    """A migration failed and was rolled back; the schema is at the last good version."""


def connect(path: Path) -> sqlite3.Connection:
    # Autocommit mode: repositories and migrations open explicit transactions themselves.
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    return conn


def discover(directory: Path) -> list[tuple[int, Path]]:
    found: list[tuple[int, Path]] = []
    for path in sorted(directory.glob("*.sql")):
        match = _MIGRATION_NAME.match(path.name)
        if not match:
            raise MigrationError(f"bad migration file name: {path.name}")
        found.append((int(match.group(1)), path))
    versions = [v for v, _ in found]
    if versions != list(range(1, len(versions) + 1)):
        raise MigrationError(f"migrations in {directory} must be numbered 1..n without gaps")
    return found


def current_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_version").fetchone()
    return int(row[0])


def migrate(conn: sqlite3.Connection, directory: Path) -> int:
    """Apply pending migrations, each in its own transaction. Returns the resulting version."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version ("
        " version INTEGER PRIMARY KEY,"
        " applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')))"
    )
    version = current_version(conn)
    migrations = discover(directory)
    if version > len(migrations):
        # A rolled-back image on a newer release's DB: safe because migrations are additive only
        # (README, "Rolling back"), so the newer tables and columns are ignored here.
        log.warning(
            "schema.newer_than_code",
            extra={"schema": directory.name, "version": version, "known": len(migrations)},
        )
        return version
    for number, path in migrations:
        if number <= version:
            continue
        sql = path.read_text(encoding="utf-8")
        try:
            # executescript would COMMIT on entry, so the transaction is opened inside the script.
            conn.executescript(f"BEGIN;\n{sql}")
            conn.execute("INSERT INTO schema_version (version) VALUES (?)", (number,))
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise MigrationError(f"{path.name} failed and was rolled back: {exc}") from exc
        log.info("migration applied", extra={"migration": path.name, "version": number})
        version = number
    return version


def open_db(path: Path, migrations: Path) -> sqlite3.Connection:
    conn = connect(path)
    try:
        migrate(conn, migrations)
    except MigrationError:
        conn.close()
        raise
    return conn
