import os
import subprocess
from pathlib import Path

import pytest

POWER = Path(__file__).resolve().parents[1] / "deploy" / "power"


def _run(script: str, tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ["PATH"],
        "TG_BRIDGE_SYSFS": str(tmp_path / "sys"),
        "TG_BRIDGE_POWER_ENV": str(tmp_path / "power.env"),
    }
    return subprocess.run(  # noqa: S603
        ["bash", str(POWER / script), *args],  # noqa: S607
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _cpu(tmp_path: Path, n: int, driver: str) -> Path:
    cpufreq = tmp_path / "sys" / "devices" / "system" / "cpu" / f"cpu{n}" / "cpufreq"
    cpufreq.mkdir(parents=True)
    (cpufreq / "scaling_driver").write_text(f"{driver}\n")
    for name in ("scaling_governor", "energy_performance_preference"):
        (cpufreq / name).write_text("performance\n")
    return cpufreq


def _aspm(tmp_path: Path) -> Path:
    policy = tmp_path / "sys" / "module" / "pcie_aspm" / "parameters" / "policy"
    policy.parent.mkdir(parents=True)
    policy.write_text("[default] performance powersave powersupersave\n")
    return policy


@pytest.mark.parametrize("driver", ["amd-pstate-epp", "intel_pstate"])
def test_tune_sets_governor_epp_and_aspm(tmp_path: Path, driver: str) -> None:
    cpu, aspm = _cpu(tmp_path, 0, driver), _aspm(tmp_path)
    result = _run("power-tune", tmp_path)
    assert result.returncode == 0, result.stderr
    assert (cpu / "scaling_governor").read_text() == "powersave"
    assert (cpu / "energy_performance_preference").read_text() == "power"
    assert aspm.read_text() == "powersupersave"


@pytest.mark.parametrize("driver", ["acpi-cpufreq", "intel_cpufreq", "amd-pstate"])
def test_tune_leaves_the_governor_alone_where_powersave_pins_the_minimum(
    tmp_path: Path, driver: str
) -> None:
    cpu = _cpu(tmp_path, 0, driver)
    _aspm(tmp_path)
    result = _run("power-tune", tmp_path)
    assert result.returncode == 0, result.stderr
    assert (cpu / "scaling_governor").read_text() == "performance\n"
    assert f"driver {driver}" in result.stdout


def test_tune_applies_an_explicit_governor_under_any_driver(tmp_path: Path) -> None:
    cpu = _cpu(tmp_path, 0, "acpi-cpufreq")
    _aspm(tmp_path)
    (tmp_path / "power.env").write_text("GOVERNOR=schedutil\n")
    result = _run("power-tune", tmp_path)
    assert result.returncode == 0, result.stderr
    assert (cpu / "scaling_governor").read_text() == "schedutil"
    assert (cpu / "energy_performance_preference").read_text() == "performance\n"


def test_tune_skips_epp_under_the_performance_governor(tmp_path: Path) -> None:
    cpu = _cpu(tmp_path, 0, "amd-pstate-epp")
    _aspm(tmp_path)
    (cpu / "energy_performance_preference").chmod(0o444)  # EBUSY on real hardware
    (tmp_path / "power.env").write_text("GOVERNOR=performance\n")
    result = _run("power-tune", tmp_path)
    assert result.returncode == 0, result.stderr
    assert (cpu / "scaling_governor").read_text() == "performance"
    assert "governor performance" in result.stdout


def test_tune_leaves_aspm_alone_with_aspm_skip(tmp_path: Path) -> None:
    cpu, aspm = _cpu(tmp_path, 0, "amd-pstate-epp"), _aspm(tmp_path)
    aspm.chmod(0o444)  # a write attempt would fail the run
    (tmp_path / "power.env").write_text("ASPM=skip\n")
    result = _run("power-tune", tmp_path)
    assert result.returncode == 0, result.stderr
    assert aspm.read_text() == "[default] performance powersave powersupersave\n"
    assert "skip ASPM" in result.stdout
    assert (cpu / "scaling_governor").read_text() == "powersave"


def test_tune_without_cpufreq_fails(tmp_path: Path) -> None:
    aspm = _aspm(tmp_path)
    result = _run("power-tune", tmp_path)
    assert result.returncode == 1
    assert "no cpufreq" in result.stderr
    assert aspm.read_text() == "powersupersave"  # the rest is still applied


def test_tune_reads_overrides_from_power_env(tmp_path: Path) -> None:
    cpu, aspm = _cpu(tmp_path, 0, "amd-pstate-epp"), _aspm(tmp_path)
    (tmp_path / "power.env").write_text("# quieter\nEPP=balance_power\n\nASPM=powersave")
    assert _run("power-tune", tmp_path).returncode == 0
    assert (cpu / "energy_performance_preference").read_text() == "balance_power"
    assert aspm.read_text() == "powersave"


@pytest.mark.parametrize(
    "line", ["EPP=$(touch /tmp/pwned)", "PATH=/tmp", "EPP=power; rm -rf /", "source x"]
)
def test_tune_rejects_anything_but_the_three_settings(tmp_path: Path, line: str) -> None:
    cpu = _cpu(tmp_path, 0, "amd-pstate-epp")
    (tmp_path / "power.env").write_text(f"{line}\n")
    result = _run("power-tune", tmp_path)
    assert result.returncode == 1
    assert "FAILED" in result.stderr
    assert (cpu / "scaling_governor").read_text() == "performance\n"


def _psu(tmp_path: Path, reading: str) -> None:
    hwmon = tmp_path / "sys" / "class" / "hwmon" / "hwmon3"
    hwmon.mkdir(parents=True)
    (hwmon / "name").write_text("corsairpsu\n")
    (hwmon / "power1_input").write_text(reading)


def test_sample_averages_the_psu_reading(tmp_path: Path) -> None:
    _psu(tmp_path, "45500000\n")
    result = _run("power-sample", tmp_path, "2")
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("samples=2 misses=0 avg=45.5 W min=45 W max=45 W")


def test_sample_counts_failed_reads_instead_of_stopping(tmp_path: Path) -> None:
    _psu(tmp_path, "")  # an aborted HID read leaves no number
    result = _run("power-sample", tmp_path, "2")
    assert result.returncode == 1
    assert "misses=2" in result.stderr
