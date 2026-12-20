import asyncio
import json
import signal
from collections.abc import Callable
from pathlib import Path

import pytest

from bridge import main as bridge_main
from bridge.core.config import load_settings
from bridge.storage import core_repo

EXAMPLE = Path(__file__).parent.parent / "config" / "groups.example.yaml"


@pytest.fixture
def env(secrets_env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    monkeypatch.setenv("BRIDGE_CONFIG_FILE", str(EXAMPLE))
    return secrets_env


async def test_run_returns_when_stopped() -> None:
    stop = asyncio.Event()
    stop.set()
    await asyncio.wait_for(bridge_main.run(stop), timeout=1)


async def test_serve_migrates_and_stops_on_sigterm(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fire the registered handler instead of signalling pytest, so a regression can't kill the run.
    loop = asyncio.get_running_loop()
    handlers: dict[int, Callable[[], object]] = {}

    def capture(sig: int, callback: Callable[[], object]) -> None:
        handlers[sig] = callback
        if sig == signal.SIGTERM:
            loop.call_soon(callback)

    monkeypatch.setattr(loop, "add_signal_handler", capture)
    settings, config = bridge_main.load()
    await asyncio.wait_for(bridge_main.serve(settings, config), timeout=2)
    assert set(handlers) == {signal.SIGTERM, signal.SIGINT}
    assert (Path(env["BRIDGE_DATA_DIR"]) / "core.db").exists()


def test_invalid_config_exits_with_config_code(
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bad = tmp_path / "groups.yaml"
    bad.write_text("groups:\n  - name: g\n    chat_id: x\n", encoding="utf-8")
    monkeypatch.setenv("BRIDGE_CONFIG_FILE", str(bad))
    with pytest.raises(SystemExit) as exc:
        bridge_main.main()
    assert exc.value.code == bridge_main.EXIT_CONFIG
    out = capsys.readouterr().out
    line = json.loads(out.strip().splitlines()[-1])
    assert line["event"] == "config invalid"
    assert "groups.0.chat_id" in line["error"]
    assert env["TELEGRAM_BOT_TOKEN"] not in out


def test_empty_token_exits_with_config_code(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")

    async def serve_reached(*args: object) -> None:
        raise AssertionError("an empty token must fail before serving")

    # Without validation main() would serve until a signal; fail fast instead of hanging.
    monkeypatch.setattr(bridge_main, "serve", serve_reached)
    with pytest.raises(SystemExit) as exc:
        bridge_main.main()
    assert exc.value.code == bridge_main.EXIT_CONFIG


def test_failed_migration_exits_nonzero(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "0001_bad.sql").write_text("CREATE TABLE t (;", encoding="utf-8")
    monkeypatch.setattr(core_repo, "CORE_MIGRATIONS", migrations)
    with pytest.raises(SystemExit) as exc:
        bridge_main.main()
    assert exc.value.code == 1


def test_main_runs_serve(env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[str] = []

    async def fake_serve(settings: object, config: object) -> None:
        called.append(type(settings).__name__)

    monkeypatch.setattr(bridge_main, "serve", fake_serve)
    bridge_main.main()
    assert called == [type(load_settings()).__name__]
