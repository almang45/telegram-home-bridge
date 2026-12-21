import json
import shutil
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from bridge import backup
from bridge.core.config import load_config
from bridge.core.updates import Reply, from_update
from bridge.handlers import REGISTRY
from bridge.handlers.base import HandlerDeps
from bridge.handlers.calorie.handler import CalorieHandler
from bridge.storage.calorie_repo import CalorieRepository
from tests.fakes import FakeModelClient, FakeTelegram, make_update
from tests.test_calorie_repo import meal

EXAMPLE = Path(__file__).parent.parent / "config" / "groups.example.yaml"
DAY = date(2026, 12, 20)
EATEN = datetime(2026, 12, 20, 5, 0, tzinfo=UTC)  # 12:00 in Asia/Jakarta


@pytest.fixture
def data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "data"
    path.mkdir()
    monkeypatch.setenv("BRIDGE_DATA_DIR", str(path))
    monkeypatch.setenv("BRIDGE_CONFIG_FILE", str(EXAMPLE))
    return path


def _seed(data: Path) -> CalorieRepository:
    """The example's calorie group with two users' meals, left open so they sit in the WAL."""
    repo = CalorieRepository.open(data / "calorie-family.db")
    for user in (1, 2):
        repo.ensure_user(user, None, 2000, "Asia/Jakarta")
        for n in range(3):
            repo.add_meal(meal(user * 10 + n, EATEN, 300 + n, user), EATEN, "confirmed")
    return repo


def _restore(snapshot: Path, target: Path) -> None:
    # The documented restore: copy the snapshot's files into an empty data dir.
    shutil.copytree(snapshot, target)


def test_restore_of_the_latest_backup_gives_the_same_today(
    data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = _seed(data)
    (data / "claude").mkdir()
    (data / "claude" / "cache.db").write_bytes(b"not a backup target")
    before = backup.today_digests(DAY)
    snapshot = backup.run(data, tmp_path / "backups", DAY)
    live.close()

    assert sorted(p.name for p in snapshot.iterdir()) == ["calorie-family.db"]
    assert not list(snapshot.glob("*-wal"))
    restored = tmp_path / "restored"
    _restore(snapshot, restored)
    monkeypatch.setenv("BRIDGE_DATA_DIR", str(restored))
    after = backup.today_digests(DAY)

    assert after == before
    assert (before[0]["users"], before[0]["meals"]) == (2, 6)
    empty = backup.today_digests(DAY - timedelta(days=1))
    assert empty[0]["today_sha256"] != before[0]["today_sha256"]
    assert empty[0]["meals"] == 0


@pytest.mark.parametrize("bridge_running", [True, False])
def test_digest_reads_a_read_only_data_dir_without_writing(
    data: Path, bridge_running: bool
) -> None:
    live = _seed(data)
    if not bridge_running:
        live.close()  # the last connection checkpoints and removes -wal/-shm
    files = sorted(p.name for p in data.iterdir())
    data.chmod(0o555)
    try:
        [digest] = backup.today_digests(DAY)
    finally:
        data.chmod(0o755)
        live.close()
    assert digest["meals"] == 6
    if not bridge_running:
        assert sorted(p.name for p in data.iterdir()) == files


def test_digest_never_creates_a_missing_db(data: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        backup.main(["today-digest", DAY.isoformat()])
    assert exc.value.code == backup.EXIT_FAILED
    assert list(data.iterdir()) == []


def test_retention_keeps_seven_daily_and_four_weekly(data: Path, tmp_path: Path) -> None:
    _seed(data).close()
    dest = tmp_path / "backups"
    first = date(2026, 11, 1)
    for n in range(40):
        backup.run(data, dest, first + timedelta(days=n))
    daily = sorted(p.name for p in (dest / "daily").iterdir())
    weekly = sorted(p.name for p in (dest / "weekly").iterdir())
    assert daily == [(first + timedelta(days=n)).isoformat() for n in range(33, 40)]
    assert weekly == ["2026-W47", "2026-W48", "2026-W49", "2026-W50"]


def test_same_day_rerun_replaces_the_snapshot(data: Path, tmp_path: Path) -> None:
    _seed(data).close()
    dest = tmp_path / "backups"
    backup.run(data, dest, DAY)
    (dest / "daily" / ".2026-12-20.partial").mkdir()  # left by a crashed run
    (dest / "daily" / ".2026-12-19.partial").mkdir()  # crashed the day before
    backup.run(data, dest, DAY)
    assert [p.name for p in (dest / "daily").iterdir()] == ["2026-12-20"]


def test_nested_group_db_keeps_its_path(data: Path, tmp_path: Path) -> None:
    (data / "sub").mkdir()
    CalorieRepository.open(data / "sub" / "x.db").close()
    snapshot = backup.run(data, tmp_path / "backups", DAY)
    assert (snapshot / "sub" / "x.db").is_file()


def test_failure_exits_nonzero_and_keeps_old_backups(
    data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    dest = tmp_path / "backups"
    monkeypatch.setenv("BRIDGE_BACKUP_DIR", str(dest))
    with pytest.raises(SystemExit) as exc:
        backup.main(["run"])
    assert exc.value.code == backup.EXIT_FAILED
    assert '"event": "backup.failed"' in capsys.readouterr().out

    _seed(data).close()
    backup.run(data, dest, DAY)
    (data / "broken.db").write_bytes(b"this is not sqlite" * 100)
    with pytest.raises(SystemExit):
        backup.main(["run"])
    assert (dest / "daily" / "2026-12-20" / "calorie-family.db").is_file()


def test_digest_command_prints_json_without_ids(
    data: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed(data).close()
    backup.main(["today-digest", DAY.isoformat()])
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line[0] == "{"]
    digests = [line for line in lines if "today_sha256" in line]
    assert digests == backup.today_digests(DAY)
    assert set(digests[0]) == {"group", "users", "meals", "today_sha256"}


def test_digest_with_bad_config_exits_78(
    data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BRIDGE_CONFIG_FILE", str(tmp_path / "missing.yaml"))
    with pytest.raises(SystemExit) as exc:
        backup.main(["today-digest", DAY.isoformat()])
    assert exc.value.code == backup.EXIT_CONFIG


async def test_digest_text_is_the_handlers_today_reply(data: Path, tmp_path: Path) -> None:
    _seed(data).close()
    config = load_config(EXAMPLE, data_dir=data, handlers=REGISTRY.keys())
    deps = HandlerDeps(config.groups[0], config, FakeModelClient(), data, FakeTelegram())
    handler = CalorieHandler(deps, now=lambda: EATEN)
    incoming = from_update(make_update(1, chat_id=-1000000000001, user_id=1, text="/today"))
    assert incoming is not None
    [reply] = await handler.handle_message(incoming)
    repo = CalorieRepository.open(data / "calorie-family.db")
    user = repo.user(1)
    assert user is not None
    assert isinstance(reply, Reply)
    assert reply.text == backup.today_text(repo, user, DAY)[0]
    repo.close()
