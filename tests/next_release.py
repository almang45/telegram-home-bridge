"""The schema a next release may have, for the rollback-compatibility tests."""

import shutil
from pathlib import Path

from bridge.storage import db


def prepare_schema(path: Path, migrations: Path, schema: str) -> None:
    """Give a new DB the schema a next release may have under the additive-only policy.

    Proves the rollback rule (README, "Rolling back"): this code keeps working on a DB that a
    newer image migrated, with a new column on every table and a new table.
    """
    if schema == "current":
        return
    conn = db.connect(path)
    try:
        db.migrate(conn, migrations)
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
                " AND name NOT LIKE 'sqlite_%' AND name != 'schema_version'"
            )
        ]
        future = path.parent / f"{migrations.name}-next-release"
        shutil.copytree(migrations, future)
        sql = "".join(
            f"ALTER TABLE {t} ADD COLUMN next_release TEXT NOT NULL DEFAULT '';\n" for t in tables
        )
        number = len(db.discover(migrations)) + 1
        (future / f"{number:04d}_next_release.sql").write_text(
            sql + "CREATE TABLE next_release (id INTEGER PRIMARY KEY);\n", encoding="utf-8"
        )
        assert db.migrate(conn, future) == number
    finally:
        conn.close()
