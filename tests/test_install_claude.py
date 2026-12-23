import hashlib
import io
from pathlib import Path
from typing import BinaryIO

import pytest

from scripts import install_claude


def _opener(body: bytes, seen: list[str]) -> install_claude.Opener:
    def opener(url: str) -> BinaryIO:
        seen.append(url)
        return io.BytesIO(body)

    return opener


def test_installs_a_matching_binary(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    body = b"fake claude"
    monkeypatch.setitem(install_claude.SHA256, "linux-x64", hashlib.sha256(body).hexdigest())
    seen: list[str] = []
    dest = tmp_path / "claude"
    install_claude.install(dest, "x86_64", _opener(body, seen))
    assert dest.read_bytes() == body
    assert dest.stat().st_mode & 0o777 == 0o755
    assert seen == [
        f"https://downloads.claude.ai/claude-code-releases/{install_claude.VERSION}/linux-x64/claude"
    ]


def test_checksum_mismatch_installs_nothing(tmp_path: Path) -> None:
    dest = tmp_path / "claude"
    with pytest.raises(install_claude.InstallError, match="mismatch"):
        install_claude.install(dest, "aarch64", _opener(b"tampered", []))
    assert list(tmp_path.iterdir()) == []


def test_download_error_installs_nothing(tmp_path: Path) -> None:
    def broken(url: str) -> BinaryIO:
        raise OSError("connection reset")

    with pytest.raises(install_claude.InstallError, match="connection reset"):
        install_claude.install(tmp_path / "claude", "amd64", broken)
    assert list(tmp_path.iterdir()) == []


def test_unknown_machine_is_rejected() -> None:
    with pytest.raises(install_claude.InstallError, match="riscv64"):
        install_claude.platform_for("riscv64")


def test_main_exits_with_the_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("scripts.install_claude.platform.machine", lambda: "riscv64")
    with pytest.raises(SystemExit, match="riscv64"):
        install_claude.main([str(tmp_path / "claude")])
    with pytest.raises(SystemExit, match="usage"):
        install_claude.main([])
