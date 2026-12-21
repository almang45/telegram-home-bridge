import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "deploy" / "bin" / "tg-bridge-build"
REPO = "ghcr.io/almang45/telegram-home-bridge"
INDEX = "sha256:" + "a" * 64
MANIFEST = "sha256:" + "b" * 64
LABEL = "io.github.almang45.tg-bridge.base"
INSTALLER = ROOT / "scripts" / "install_claude.py"
CLAUDE_VERSION = "io.github.almang45.tg-bridge.claude-version"
INSTALLER_SHA = "io.github.almang45.tg-bridge.installer-sha256"


class Host:
    def __init__(self, tmp_path: Path) -> None:
        self.state_file = tmp_path / "podman.json"
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        podman = bin_dir / "podman"
        fake = ROOT / "tests" / "fake_podman.py"
        podman.write_text(f'#!/bin/sh\nexec {sys.executable} {fake} "$@"\n')
        podman.chmod(0o755)
        self.env = {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "FAKE_PODMAN_STATE": str(self.state_file),
        }
        self.save({"images": {}, "calls": []})
        # As the runbook installs it: the release's installer next to the Containerfile.
        self.build_dir = tmp_path / ".local" / "share" / "tg-bridge" / "build"
        self.build_dir.mkdir(parents=True)
        shutil.copy(INSTALLER, self.build_dir / "install_claude.py")

    def save(self, state: dict[str, Any]) -> None:
        self.state_file.write_text(json.dumps(state))

    def state(self) -> dict[str, Any]:
        loaded: dict[str, Any] = json.loads(self.state_file.read_text())
        return loaded

    def publish(
        self,
        ref: str,
        digest: str,
        repo_digests: list[str],
        labels: dict[str, str] | None = None,
    ) -> None:
        state = self.state()
        state["images"][ref] = {
            "digest": digest,
            "repo_digests": repo_digests,
            "labels": labels or {},
        }
        self.save(state)

    def calls(self) -> list[list[str]]:
        calls: list[list[str]] = self.state()["calls"]
        return calls

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603
            ["bash", str(BUILD), *args],  # noqa: S607
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )

    def label(self, key: str, image: str = "localhost/tg-bridge:latest") -> str:
        labels: dict[str, str] = self.state()["images"][image]["labels"]
        return labels[key]

    def base_label(self, image: str = "localhost/tg-bridge:latest") -> str:
        return self.label(LABEL, image)


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path)


@pytest.mark.parametrize("order", [[INDEX, MANIFEST], [MANIFEST, INDEX]])
def test_records_the_index_digest_whatever_the_order(host: Host, order: list[str]) -> None:
    host.publish(f"{REPO}:0.4.0", MANIFEST, [f"{REPO}@{d}" for d in order])
    result = host.run(f"{REPO}:0.4.0")
    assert result.returncode == 0, result.stderr
    assert host.base_label() == f"{REPO}@{INDEX}"


def test_single_arch_image_records_its_manifest_digest(host: Host) -> None:
    host.publish(f"{REPO}:0.4.0", MANIFEST, [f"{REPO}@{MANIFEST}"])
    assert host.run(f"{REPO}:0.4.0").returncode == 0
    assert host.base_label() == f"{REPO}@{MANIFEST}"


def test_ignores_digests_of_other_repositories(host: Host) -> None:
    other = "registry.example:5000/mirror/telegram-home-bridge"
    host.publish(
        f"{REPO}:0.4.0",
        MANIFEST,
        [f"{other}@sha256:{'c' * 64}", f"{REPO}@{INDEX}", f"{REPO}@{MANIFEST}"],
    )
    assert host.run(f"{REPO}:0.4.0").returncode == 0
    assert host.base_label() == f"{REPO}@{INDEX}"


def test_registry_port_is_not_taken_for_a_tag(host: Host) -> None:
    repo = "registry.example:5000/telegram-home-bridge"
    host.publish(f"{repo}:0.4.0", MANIFEST, [f"{repo}@{INDEX}", f"{repo}@{MANIFEST}"])
    assert host.run(f"{repo}:0.4.0").returncode == 0
    assert host.base_label() == f"{repo}@{INDEX}"


def test_a_digest_reference_is_recorded_as_given(host: Host) -> None:
    ref = f"{REPO}@{INDEX}"
    host.publish(ref, MANIFEST, [f"{REPO}@{INDEX}", f"{REPO}@{MANIFEST}"])
    assert host.run(ref).returncode == 0
    assert host.base_label() == ref


def test_ambiguous_index_digests_fail(host: Host) -> None:
    digests = [f"{REPO}@{INDEX}", f"{REPO}@sha256:{'d' * 64}", f"{REPO}@{MANIFEST}"]
    host.publish(f"{REPO}:0.4.0", MANIFEST, digests)
    result = host.run(f"{REPO}:0.4.0")
    assert result.returncode == 1
    assert "several index digests" in result.stderr
    assert "localhost/tg-bridge:latest" not in host.state()["images"]


def _installer_labels(text: bytes, version: str) -> dict[str, str]:
    return {
        CLAUDE_VERSION: version,
        INSTALLER_SHA: hashlib.sha256(text).hexdigest(),
        "org.opencontainers.image.version": "0.5.0",
    }


def _pinned_version() -> str:
    for line in INSTALLER.read_text().splitlines():
        if line.startswith("VERSION = "):
            return line.split('"')[1]
    raise AssertionError("no VERSION in install_claude.py")


def test_matching_installer_builds_and_stamps_the_cli_version(host: Host) -> None:
    labels = _installer_labels(INSTALLER.read_bytes(), _pinned_version())
    host.publish(f"{REPO}:0.5.0", MANIFEST, [f"{REPO}@{MANIFEST}"], labels)
    result = host.run(f"{REPO}:0.5.0")
    assert result.returncode == 0, result.stderr
    assert host.label(CLAUDE_VERSION) == _pinned_version()


def test_stale_build_dir_is_refused_with_the_release_to_refresh_from(host: Host) -> None:
    labels = _installer_labels(b"a newer installer", "9.9.9")
    host.publish(f"{REPO}:0.5.0", MANIFEST, [f"{REPO}@{MANIFEST}"], labels)
    result = host.run(f"{REPO}:0.5.0")
    assert result.returncode == 1
    assert "refresh install_claude.py and Containerfile from release 0.5.0" in result.stderr
    assert "9.9.9" in result.stderr
    assert [c[0] for c in host.calls()].count("build") == 0


def test_an_image_without_installer_labels_is_still_bundled(host: Host) -> None:
    host.publish(f"{REPO}:0.3.0", MANIFEST, [f"{REPO}@{MANIFEST}"])
    result = host.run(f"{REPO}:0.3.0")
    assert result.returncode == 0, result.stderr
    assert "predates the installer labels" in result.stdout


def test_missing_installer_fails(host: Host) -> None:
    (host.build_dir / "install_claude.py").unlink()
    host.publish(f"{REPO}:0.5.0", MANIFEST, [f"{REPO}@{MANIFEST}"])
    assert host.run(f"{REPO}:0.5.0").returncode != 0
    assert [c[0] for c in host.calls()].count("build") == 0
