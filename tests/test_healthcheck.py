from pathlib import Path

import pytest

from bridge import healthcheck


def test_writable_dir_is_healthy(tmp_path: Path) -> None:
    assert healthcheck.check(tmp_path)


def test_missing_dir_is_unhealthy(tmp_path: Path) -> None:
    assert not healthcheck.check(tmp_path / "missing")


def test_data_dir_from_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BRIDGE_DATA_DIR", str(tmp_path))
    assert healthcheck.data_dir() == tmp_path


@pytest.mark.parametrize(("exists", "code"), [(True, 0), (False, 1)])
def test_main_exit_code(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, exists: bool, code: int
) -> None:
    monkeypatch.setenv("BRIDGE_DATA_DIR", str(tmp_path if exists else tmp_path / "missing"))
    with pytest.raises(SystemExit) as exc:
        healthcheck.main()
    assert exc.value.code == code
