import os
import runpy
import time
from pathlib import Path

import pytest

from bridge import healthcheck


def test_writable_dir_is_healthy(tmp_path: Path) -> None:
    assert healthcheck.check(tmp_path)


def test_missing_dir_is_unhealthy(tmp_path: Path) -> None:
    assert not healthcheck.check(tmp_path / "missing")


def test_env_overrides(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BRIDGE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("BRIDGE_HEARTBEAT_FILE", str(tmp_path / "hb"))
    monkeypatch.setenv("BRIDGE_HEARTBEAT_MAX_AGE_S", "5")
    assert healthcheck.data_dir() == tmp_path
    assert healthcheck.heartbeat_file() == tmp_path / "hb"
    assert healthcheck.max_age_s() == 5


def test_heartbeat_freshness(tmp_path: Path) -> None:
    hb = tmp_path / "hb"
    assert not healthcheck.heartbeat_fresh(hb, 10)
    hb.touch()
    assert healthcheck.heartbeat_fresh(hb, 10)
    assert not healthcheck.heartbeat_fresh(hb, 10, now=time.time() + 11)


@pytest.mark.parametrize(("age", "data_ok", "code"), [(0, True, 0), (999, True, 1), (0, False, 1)])
def test_main_exit_code(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, age: float, data_ok: bool, code: int
) -> None:
    hb = tmp_path / "hb"
    hb.touch()
    stamp = time.time() - age
    os.utime(hb, (stamp, stamp))
    monkeypatch.setenv("BRIDGE_HEARTBEAT_FILE", str(hb))
    monkeypatch.setenv("BRIDGE_DATA_DIR", str(tmp_path if data_ok else tmp_path / "missing"))
    with pytest.raises(SystemExit) as exc:
        healthcheck.main()
    assert exc.value.code == code


def test_runs_as_module(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BRIDGE_HEARTBEAT_FILE", str(tmp_path / "missing"))
    with pytest.raises(SystemExit) as exc:
        runpy.run_module("bridge.healthcheck", run_name="__main__")
    assert exc.value.code == 1
