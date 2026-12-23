import asyncio
import json
import signal
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from telegram.error import InvalidToken

from bridge import main as bridge_main
from bridge.core.config import ConfigError
from bridge.core.logging import configure_logging
from bridge.storage import core_repo
from tests.fakes import FakeModelClient, FakeTelegram, ScriptedModel, make_update
from tests.test_calorie_handler import item, meal_payload

EXAMPLE = Path(__file__).parent.parent / "config" / "groups.example.yaml"
EXAMPLE_CHAT = -1000000000001
EXAMPLE_USER = 100000001


@pytest.fixture
def env(
    secrets_env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> dict[str, str]:
    monkeypatch.setenv("BRIDGE_CONFIG_FILE", str(EXAMPLE))
    monkeypatch.setenv("BRIDGE_HEARTBEAT_FILE", str(tmp_path / "hb"))
    monkeypatch.setattr("bridge.main.shutil.which", lambda name: f"/fake/bin/{name}")
    return secrets_env


async def test_run_end_to_end_with_calorie(
    env: dict[str, str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging(secrets=[env["TELEGRAM_BOT_TOKEN"]])
    settings, config = bridge_main.load()
    text = "rendang 1 potong"
    tg = FakeTelegram([make_update(1, chat_id=EXAMPLE_CHAT, user_id=EXAMPLE_USER, text=text)])
    stop = asyncio.Event()
    model = ScriptedModel(meal_payload(item("rendang sapi", 80, 190)))
    task = asyncio.create_task(bridge_main.run(settings, config, tg, model, stop))
    for _ in range(200):
        if tg.sent:
            break
        await asyncio.sleep(0.005)
    stop.set()
    await asyncio.wait_for(task, timeout=3)
    [reply] = tg.replies
    assert reply.text.splitlines()[1] == "• rendang sapi — 80 g — 190 kkal"
    assert tg.commands[EXAMPLE_CHAT][:2] == ("today", "week")
    assert reply.buttons
    assert (tmp_path / "hb").exists()
    out = capsys.readouterr().out
    lines = [json.loads(line) for line in out.splitlines()]
    update_lines = [line for line in lines if line["update_id"] == 1]
    assert {line["event"] for line in update_lines} >= {"update.queued", "handler.done"}
    assert len({line["correlation_id"] for line in update_lines}) == 1
    assert all(line["chat_id"] == EXAMPLE_CHAT for line in update_lines)
    # Neither the user's text nor model output is logged.
    assert "rendang" not in out
    assert env["TELEGRAM_BOT_TOKEN"] not in out
    assert lines[-1]["event"] == "bridge stopped"
    assert "alerts.disabled" in {line["event"] for line in lines}


async def test_serve_registers_signals_and_closes_bot(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.get_running_loop()
    handlers: dict[int, Callable[[], object]] = {}
    events: list[str] = []

    def capture(sig: int, callback: Callable[[], object]) -> None:
        handlers[sig] = callback

    class FakeBot:
        def __init__(self, token: str) -> None:
            events.append("init")

        async def __aenter__(self) -> "FakeBot":
            events.append("enter")
            return self

        async def __aexit__(self, *exc: object) -> None:
            events.append("exit")

    async def fake_run(*args: Any) -> None:
        events.append("run")

    monkeypatch.setattr(loop, "add_signal_handler", capture)
    monkeypatch.setattr(bridge_main, "Bot", FakeBot)
    monkeypatch.setattr(bridge_main, "run", fake_run)
    settings, config = bridge_main.load()
    await asyncio.wait_for(bridge_main.serve(settings, config, Path("claude")), timeout=2)
    assert set(handlers) == {signal.SIGTERM, signal.SIGINT}
    assert events == ["init", "enter", "run", "exit"]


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


def test_missing_claude_cli_exits_with_config_code(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("bridge.main.shutil.which", lambda name: None)

    async def serve_reached(*args: object) -> None:
        raise AssertionError("a missing CLI must fail before serving")

    monkeypatch.setattr(bridge_main, "serve", serve_reached)
    with pytest.raises(SystemExit) as exc:
        bridge_main.main()
    assert exc.value.code == bridge_main.EXIT_CONFIG
    assert "claude CLI not found" in capsys.readouterr().out


def test_rejected_token_exits_with_config_code(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_serve(*args: object) -> None:
        raise InvalidToken("Unauthorized")

    monkeypatch.setattr(bridge_main, "serve", fake_serve)
    with pytest.raises(SystemExit) as exc:
        bridge_main.main()
    assert exc.value.code == bridge_main.EXIT_CONFIG


def test_runtime_error_exits_with_runtime_code(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "0001_bad.sql").write_text("CREATE TABLE t (;", encoding="utf-8")
    monkeypatch.setattr(core_repo, "CORE_MIGRATIONS", migrations)

    async def fake_serve(settings: Any, config: Any, claude: Path) -> None:
        await bridge_main.run(settings, config, FakeTelegram(), FakeModelClient(), asyncio.Event())

    monkeypatch.setattr(bridge_main, "serve", fake_serve)
    with pytest.raises(SystemExit) as exc:
        bridge_main.main()
    assert exc.value.code == bridge_main.EXIT_RUNTIME


def test_handler_config_error_exits_with_config_code(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_serve(*args: object) -> None:
        raise ConfigError("groups.g.db: required for the calorie handler")

    monkeypatch.setattr(bridge_main, "serve", fake_serve)
    with pytest.raises(SystemExit) as exc:
        bridge_main.main()
    assert exc.value.code == bridge_main.EXIT_CONFIG
