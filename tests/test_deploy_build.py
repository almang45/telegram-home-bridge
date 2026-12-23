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
UPDATE = ROOT / "deploy" / "bin" / "tg-bridge-update"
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
        # The bridge unit is active unless FAKE_UNIT_INACTIVE is set; flock is util-linux (absent
        # on macOS), and a single test process never contends for the lock.
        systemctl = bin_dir / "systemctl"
        systemctl.write_text('#!/bin/sh\n[ -z "$FAKE_UNIT_INACTIVE" ]\n')
        systemctl.chmod(0o755)
        flock = bin_dir / "flock"
        flock.write_text("#!/bin/sh\nexit 0\n")
        flock.chmod(0o755)
        self.env = {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "FAKE_PODMAN_STATE": str(self.state_file),
            "TG_BRIDGE_PULL_WAIT_S": "0",
        }
        self.state_dir = tmp_path / ".local" / "state" / "tg-bridge"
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

    def update(self, **changes: Any) -> None:
        state = self.state()
        state.update(changes)
        self.save(state)

    def calls(self) -> list[list[str]]:
        calls: list[list[str]] = self.state()["calls"]
        return calls

    def run(self, *args: str, script: Path = BUILD) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603
            ["bash", str(script), *args],  # noqa: S607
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


STABLE = f"{REPO}:stable"
LATEST = "localhost/tg-bridge:latest"
PREVIOUS = "localhost/tg-bridge:previous"


def _release(host: Host, n: int) -> None:
    host.publish(STABLE, f"sha256:{n}", [f"{REPO}@sha256:{n}"])


def _deployed(host: Host, n: int) -> None:
    """:latest built from release n, the way tg-bridge-build labels it."""
    _release(host, n)
    assert host.run(STABLE).returncode == 0


def _image_id(host: Host, ref: str) -> str:
    image: dict[str, str] = host.state()["images"][ref]
    return image["digest"]


def test_a_new_release_moves_latest_to_previous_and_drops_next(host: Host) -> None:
    _deployed(host, 1)
    old = _image_id(host, LATEST)
    _release(host, 2)
    assert host.run(STABLE).returncode == 0
    images = host.state()["images"]
    assert _image_id(host, PREVIOUS) == old
    assert host.base_label() == f"{REPO}@sha256:2"
    assert "localhost/tg-bridge:next" not in images


def test_a_failed_build_keeps_latest_and_previous(host: Host) -> None:
    _deployed(host, 1)
    _release(host, 2)
    assert host.run(STABLE).returncode == 0
    before = {ref: _image_id(host, ref) for ref in (LATEST, PREVIOUS)}
    _release(host, 3)
    host.update(build_fails=True)
    assert host.run(STABLE).returncode != 0
    assert {ref: _image_id(host, ref) for ref in (LATEST, PREVIOUS)} == before


def test_same_release_is_not_rebuilt(host: Host) -> None:
    _deployed(host, 1)
    result = host.run(STABLE)
    assert result.returncode == 0
    assert "up to date" in result.stdout
    assert [c[0] for c in host.calls()].count("build") == 1


def test_hold_keeps_the_image_without_pulling(host: Host) -> None:
    _deployed(host, 1)
    host.state_dir.mkdir(parents=True, exist_ok=True)
    (host.state_dir / "hold").touch()
    _release(host, 2)
    calls = len(host.calls())
    result = host.run(STABLE)
    assert result.returncode == 0
    assert "hold" in result.stdout
    assert len(host.calls()) == calls
    assert host.base_label() == f"{REPO}@sha256:1"


def test_a_rolled_back_base_is_not_built_again(host: Host) -> None:
    _deployed(host, 1)
    host.state_dir.mkdir(parents=True, exist_ok=True)
    (host.state_dir / "failed-base").write_text("sha256:2\n")
    _release(host, 2)
    result = host.run(STABLE)
    assert result.returncode == 0
    assert "rolled back before" in result.stdout
    assert host.base_label() == f"{REPO}@sha256:1"
    _release(host, 3)
    assert host.run(STABLE).returncode == 0
    assert host.base_label() == f"{REPO}@sha256:3"


def test_pull_is_retried_until_the_network_is_up(host: Host) -> None:
    _release(host, 1)
    host.update(pull_failures=2)
    assert host.run(STABLE).returncode == 0
    assert [c[0] for c in host.calls()].count("pull") == 3


def test_pull_gives_up_after_the_last_try(host: Host) -> None:
    _release(host, 1)
    host.update(pull_failures=99)
    host.env["TG_BRIDGE_PULL_TRIES"] = "4"
    result = host.run(STABLE)
    assert result.returncode == 1
    assert "failed 4 times" in result.stderr
    assert LATEST not in host.state()["images"]


def _auto_update(host: Host, outcome: str) -> None:
    host.update(outputs={"auto-update --format": f"tg-bridge.service {LATEST} {outcome}\n"})


def test_update_records_a_rolled_back_base_and_skips_the_prune(host: Host) -> None:
    _deployed(host, 1)
    _release(host, 2)
    _auto_update(host, "rolled back")
    result = host.run(script=UPDATE)
    assert result.returncode == 1
    assert (host.state_dir / "failed-base").read_text() == "sha256:2\n"
    assert 'result "rolled back"' in result.stderr
    assert not [c for c in host.calls() if c[:2] == ["image", "prune"]]


def test_a_successful_update_prunes_only_bridge_images(host: Host) -> None:
    _deployed(host, 1)
    _release(host, 2)
    _auto_update(host, "true")
    result = host.run(script=UPDATE)
    assert result.returncode == 0, result.stderr
    assert not (host.state_dir / "failed-base").exists()
    assert host.calls()[-1] == [
        "image",
        "prune",
        "-f",
        "--filter",
        "label=org.opencontainers.image.source=https://github.com/almang45/telegram-home-bridge",
    ]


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


def test_update_skips_a_stopped_bridge_before_building(host: Host) -> None:
    _deployed(host, 1)
    _release(host, 2)
    calls = len(host.calls())
    host.env["FAKE_UNIT_INACTIVE"] = "1"
    result = host.run(script=UPDATE)
    assert result.returncode == 0
    assert "not running" in result.stdout
    assert len(host.calls()) == calls
    assert host.base_label() == f"{REPO}@sha256:1"


def test_a_rollback_restores_previous_to_the_image_before_the_update(host: Host) -> None:
    _deployed(host, 1)
    _release(host, 2)
    assert host.run(STABLE).returncode == 0  # :latest from 2, :previous from 1
    before = _image_id(host, PREVIOUS)
    _release(host, 3)
    _auto_update(host, "rolled back")
    assert host.run(script=UPDATE).returncode == 1
    assert _image_id(host, PREVIOUS) == before


def test_a_failure_without_a_new_build_records_nothing(host: Host) -> None:
    _deployed(host, 1)
    host.update(exit_codes={"auto-update --format": 125})
    assert host.run(script=UPDATE).returncode == 125
    assert not (host.state_dir / "failed-base").exists()


def test_update_records_the_base_when_auto_update_itself_fails(host: Host) -> None:
    _deployed(host, 1)
    _release(host, 2)
    host.update(exit_codes={"auto-update --format": 125})
    result = host.run(script=UPDATE)
    assert result.returncode == 125
    assert "exit 125" in result.stderr
    assert (host.state_dir / "failed-base").read_text() == "sha256:2\n"


def test_update_without_a_bridge_line_counts_as_failed(host: Host) -> None:
    _deployed(host, 1)
    _release(host, 2)
    host.update(outputs={"auto-update --format": "other.service img true\n"})
    result = host.run(script=UPDATE)
    assert result.returncode == 1
    assert '"none"' in result.stderr
    assert (host.state_dir / "failed-base").exists()


def test_build_takes_the_lock_in_the_state_dir(host: Host) -> None:
    _release(host, 1)
    assert host.run(STABLE).returncode == 0
    assert (host.state_dir / "lock").exists()
