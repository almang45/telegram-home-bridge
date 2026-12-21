"""bridge-backup: consistent SQLite snapshots with retention, and a /today digest to test restores.

    bridge-backup run                 # every DB under $BRIDGE_DATA_DIR -> $BRIDGE_BACKUP_DIR
    bridge-backup today-digest DAY    # per calorie group: sha256 over every user's /today on DAY

Run inside the bridge image (deploy/systemd/tg-bridge-backup.service): the host has no sqlite3.
"""

import argparse
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from bridge.core.config import ConfigError, load_config
from bridge.core.logging import configure_logging
from bridge.handlers import REGISTRY
from bridge.handlers.calorie import render
from bridge.healthcheck import data_dir
from bridge.storage.calorie_repo import CalorieRepository, User

log = logging.getLogger(__name__)

KEEP_DAILY = 7
KEEP_WEEKLY = 4
# The Claude Code CLI's own state: recreated on start, never restored (backup-restore.md).
_SKIP_DIRS = frozenset({"claude"})
EXIT_FAILED = 1
EXIT_CONFIG = 78


class BackupError(Exception):
    """A snapshot is missing or failed its integrity check; the previous backups are untouched."""


def backup_dir() -> Path:
    return Path(os.environ.get("BRIDGE_BACKUP_DIR", "/backup"))


def databases(source: Path) -> list[Path]:
    return sorted(
        p
        for p in source.rglob("*.db")
        if not _SKIP_DIRS.intersection(p.relative_to(source).parts[:-1])
    )


def snapshot(src: Path, dest: Path) -> None:
    """Copy one DB with SQLite's online backup API: consistent and WAL-safe while it is in use."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Not mode=ro: a read-only connection cannot create the -shm a WAL DB needs once the bot
    # stopped and removed it. The backup API only reads from the source.
    source = sqlite3.connect(src)
    try:
        target = sqlite3.connect(dest)
        try:
            source.backup(target)
            # One self-contained file: no -wal next to the copy.
            target.execute("PRAGMA journal_mode=DELETE")
            result = target.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            target.close()
    finally:
        source.close()
    if result != "ok":
        raise BackupError(f"{dest.name}: integrity_check failed: {result}")


def _prune(directory: Path, keep: int) -> list[str]:
    snapshots = sorted(p for p in directory.iterdir() if not p.name.startswith("."))
    removed = snapshots[:-keep] if len(snapshots) > keep else []
    for path in removed:
        shutil.rmtree(path)
    return [p.name for p in removed]


def run(source: Path, dest: Path, today: date) -> Path:
    """Snapshot every DB into daily/<today>; the first of each ISO week also goes to weekly/."""
    dbs = databases(source)
    if not dbs:
        raise BackupError(f"no databases under {source}")
    daily, weekly = dest / "daily", dest / "weekly"
    partial = daily / f".{today.isoformat()}.partial"
    if partial.exists():
        shutil.rmtree(partial)
    for db in dbs:
        snapshot(db, partial / db.relative_to(source))
    day = daily / today.isoformat()
    if day.exists():
        # A second run on the same day replaces that day's snapshot.
        shutil.rmtree(day)
    partial.rename(day)
    year, week, _ = today.isocalendar()
    weekly.mkdir(parents=True, exist_ok=True)
    week_dir = weekly / f"{year}-W{week:02d}"
    if not week_dir.exists():
        shutil.copytree(day, week_dir)
    pruned = _prune(daily, KEEP_DAILY) + _prune(weekly, KEEP_WEEKLY)
    log.info(
        "backup.done",
        extra={"snapshot": day.name, "files": len(dbs), "weekly": week_dir.name, "pruned": pruned},
    )
    return day


def today_text(repo: CalorieRepository, user: User, day: date) -> str:
    # Same steps as CalorieHandler._today, which must keep building its reply from render only.
    tz = ZoneInfo(user.tz)
    meals = repo.counted_meals(user.telegram_id, day, day, tz)
    return render.today_text(meals, day=day, tz=tz, target_kcal=user.daily_target_kcal)


def today_digests(day: date) -> list[dict[str, object]]:
    """Per calorie group, a hash of every user's /today text: equal before and after a restore.

    A hash, so the output carries no meal data or user ids.
    """
    config_file = Path(os.environ.get("BRIDGE_CONFIG_FILE", "config/groups.yaml"))
    config = load_config(config_file, data_dir=data_dir(), handlers=REGISTRY.keys())
    digests: list[dict[str, object]] = []
    for group in config.groups:
        if group.handler != "calorie" or group.db is None:
            continue
        repo = CalorieRepository.open(group.db)
        try:
            users = repo.users()
            digest = hashlib.sha256()
            for user in users:
                digest.update(today_text(repo, user, day).encode() + b"\0")
        finally:
            repo.close()
        digests.append(
            {"group": group.name, "users": len(users), "today_sha256": digest.hexdigest()}
        )
    return digests


def main(argv: list[str] | None = None) -> None:
    configure_logging()
    parser = argparse.ArgumentParser(prog="bridge-backup")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="snapshot every DB and apply retention")
    digest = commands.add_parser("today-digest", help="hash every user's /today on DAY")
    digest.add_argument("day", type=date.fromisoformat)
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            run(data_dir(), backup_dir(), datetime.now(UTC).date())
        else:
            for line in today_digests(args.day):
                print(json.dumps(line, sort_keys=True))
    except ConfigError as exc:
        log.critical("config invalid", extra={"error": str(exc)})
        sys.exit(EXIT_CONFIG)
    except (BackupError, OSError, sqlite3.Error) as exc:
        log.critical("backup.failed", extra={"error": f"{type(exc).__name__}: {exc}"})
        sys.exit(EXIT_FAILED)
