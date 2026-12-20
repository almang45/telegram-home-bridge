import asyncio
import json
import logging
import subprocess
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, SecretStr

from bridge.core import model as model_mod
from bridge.core.logging import JsonFormatter
from bridge.core.model import (
    CALL_TIMEOUT_S,
    WORST_CASE_S,
    ClaudeCliModelClient,
    Image,
    MaxTokensError,
    ModelAPIError,
    ModelAuthError,
    ModelError,
    ModelQuotaError,
    ModelTimeoutError,
    RefusalError,
    SchemaMismatchError,
)
from tests.fake_cli import TOKEN, FakeCli, fake_cli, result


class Meal(BaseModel):
    name: str
    kcal: int


async def _complete(cli: FakeCli) -> Meal:
    return await cli.client.complete(Meal, model="claude-sonnet-5-5", system="sys", prompt="p")


def _alive(pid: int) -> bool:
    # ps, not kill(0): a zombie still answers kill(0).
    ps = subprocess.run(  # noqa: S603
        ["ps", "-o", "stat=", "-p", str(pid)],  # noqa: S607
        check=False,
        capture_output=True,
        text=True,
    )
    state = ps.stdout.strip()
    return bool(state) and not state.startswith("Z")


async def test_returns_validated_object_and_sends_images_on_stdin(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cli = fake_cli(tmp_path, result({"name": "rice", "kcal": 200}))
    caplog.set_level(logging.INFO)
    meal = await cli.client.complete(
        Meal,
        model="claude-sonnet-5-5",
        system="system prompt",
        prompt="what is this",
        images=[Image("image/jpeg", b"\xff\xd8jpeg")],
    )
    assert meal == Meal(name="rice", kcal=200)
    message = json.loads(cli.record()["stdin"])
    image, text = message["message"]["content"]
    assert message["type"] == "user"
    assert image["source"] == {"type": "base64", "media_type": "image/jpeg", "data": "/9hqcGVn"}
    assert text == {"type": "text", "text": "what is this"}
    call = next(r for r in caplog.records if r.getMessage() == "model.call")
    assert (call.exit_code, call.model) == (0, "claude-sonnet-5-5")  # type: ignore[attr-defined]
    assert "what is this" not in caplog.text
    assert "rice" not in caplog.text


async def test_argv_isolates_the_cli_and_gives_it_no_tools(tmp_path: Path) -> None:
    cli = fake_cli(tmp_path, result({"name": "rice", "kcal": 1}))
    await _complete(cli)
    rec = cli.record()
    argv: list[str] = rec["argv"]

    def value(flag: str) -> str:
        return argv[argv.index(flag) + 1]

    assert argv[0] == "--print"
    assert value("--tools") == ""
    assert value("--setting-sources") == ""
    assert value("--input-format") == value("--output-format") == "stream-json"
    assert value("--model") == "claude-sonnet-5-5"
    assert value("--system-prompt") == "sys"
    assert {"--strict-mcp-config", "--no-session-persistence", "--disable-slash-commands"} <= set(
        argv
    )
    assert "--safe-mode" in argv
    assert "--mcp-config" not in argv
    assert "--bare" not in argv  # bare mode ignores OAuth tokens
    assert set(json.loads(value("--json-schema"))["required"]) == {"name", "kcal"}
    # The prompt goes over stdin, the token over env: neither shows in `ps`.
    assert "p" not in argv
    assert not any(TOKEN in a for a in argv)


async def test_env_is_built_from_scratch_with_a_bot_only_config_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:leak")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-pass")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude"))
    cli = fake_cli(tmp_path, result({"name": "rice", "kcal": 1}))
    await _complete(cli)
    rec = cli.record()
    env: dict[str, str] = rec["env"]
    home = tmp_path / "data" / "claude"
    assert env["CLAUDE_CONFIG_DIR"] == env["HOME"] == str(home)
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN
    assert Path(rec["cwd"]).resolve() == (home / "work").resolve()
    assert "TELEGRAM_BOT_TOKEN" not in env
    assert not any(k.startswith("ANTHROPIC_") for k in env)
    assert env["CLAUDE_CODE_MAX_RETRIES"] == "2"
    assert env["DISABLE_AUTOUPDATER"] == env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "1"


@pytest.mark.parametrize(
    "structured",
    [{"name": "rice"}, {"name": "rice", "kcal": "lots"}, None, "not an object"],
)
async def test_structured_output_is_revalidated(tmp_path: Path, structured: Any) -> None:
    with pytest.raises(SchemaMismatchError):
        await _complete(fake_cli(tmp_path, result(structured)))


async def test_structured_output_retries_exhausted_is_schema_error(tmp_path: Path) -> None:
    event = result(None, subtype="error_max_structured_output_retries", is_error=True)
    with pytest.raises(SchemaMismatchError):
        await _complete(fake_cli(tmp_path, event, exit_code=1))


async def test_refusal_is_typed_error(tmp_path: Path) -> None:
    with pytest.raises(RefusalError):
        await _complete(fake_cli(tmp_path, result(None, stop_reason="refusal")))


async def test_max_tokens_is_typed_error(tmp_path: Path) -> None:
    with pytest.raises(MaxTokensError):
        await _complete(fake_cli(tmp_path, result(None, stop_reason="max_tokens")))


def _api_error(status: int | None, error: str) -> tuple[dict[str, Any], dict[str, Any]]:
    assistant = {"type": "assistant", "error": error, "message": {"content": []}}
    return assistant, result(
        None, is_error=True, api_error_status=status, result=f"API Error: {status} {TOKEN}"
    )


@pytest.mark.parametrize(
    ("status", "error", "expected"),
    [
        (401, "authentication_failed", ModelAuthError),
        (None, "authentication_failed", ModelAuthError),  # no credential at all
        (403, "unknown", ModelAuthError),
        (429, "rate_limit", ModelQuotaError),
        (None, "billing_error", ModelQuotaError),
        (529, "server_error", ModelAPIError),
    ],
)
async def test_api_errors_are_typed(
    tmp_path: Path, status: int | None, error: str, expected: type[ModelError]
) -> None:
    with pytest.raises(expected) as exc:
        await _complete(fake_cli(tmp_path, *_api_error(status, error), exit_code=1))
    assert type(exc.value) is expected


async def test_rejected_rate_limit_event_is_quota_error(tmp_path: Path) -> None:
    limit = {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}}
    event = result(None, is_error=True, api_error_status=None)
    with pytest.raises(ModelQuotaError):
        await _complete(fake_cli(tmp_path, limit, event, exit_code=1))


@pytest.mark.parametrize(
    ("raw", "exit_code"),
    [("", 2), ("error: unknown option '--safe-mode'\n", 1), ('{"type": "result"}\n', 0)],
)
async def test_missing_or_malformed_result_is_typed(
    tmp_path: Path, raw: str, exit_code: int
) -> None:
    with pytest.raises(ModelError):
        await _complete(fake_cli(tmp_path, raw=raw, exit_code=exit_code))


async def test_nonzero_exit_after_success_is_api_error(tmp_path: Path) -> None:
    with pytest.raises(ModelAPIError):
        await _complete(fake_cli(tmp_path, result({"name": "rice", "kcal": 1}), exit_code=3))


async def test_cli_not_startable_is_api_error(tmp_path: Path) -> None:
    cli = fake_cli(tmp_path)
    cli.client._executable = tmp_path / "missing"
    with pytest.raises(ModelAPIError, match="FileNotFoundError"):
        await _complete(cli)


async def test_oversized_output_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(model_mod, "MAX_STDOUT_BYTES", 100)
    with pytest.raises(SchemaMismatchError, match="exceeded"):
        await _complete(fake_cli(tmp_path, raw="x" * 1000 + "\n"))


async def test_early_exit_without_reading_stdin_is_reported(tmp_path: Path) -> None:
    cli = fake_cli(tmp_path, read_stdin=False, exit_code=1)
    with pytest.raises(ModelAPIError, match="without a result"):
        await cli.client.complete(
            Meal, model="m", system="s", prompt="p", images=[Image("image/png", b"x" * 2_000_000)]
        )


async def test_timeout_kills_the_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(model_mod, "CALL_TIMEOUT_S", 0.5)
    cli = fake_cli(tmp_path, sleep_s=300, spawn_child=True)
    with pytest.raises(ModelTimeoutError):
        await _complete(cli)
    rec = cli.record()
    assert not _alive(rec["pid"])
    await _wait_dead(rec["child_pid"])
    failed = next(r for r in caplog.records if r.getMessage() == "model.call_failed")
    assert failed.error == "ModelTimeoutError"  # type: ignore[attr-defined]


async def test_cancel_kills_the_process_group(tmp_path: Path) -> None:
    cli = fake_cli(tmp_path, sleep_s=300, spawn_child=True)
    task = asyncio.create_task(_complete(cli))
    for _ in range(400):
        if cli.record_file.exists() and "stdin" in cli.record():
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    rec = cli.record()
    assert not _alive(rec["pid"])
    await _wait_dead(rec["child_pid"])


async def _wait_dead(pid: int) -> None:
    # The grandchild is reparented to init, which reaps it shortly after SIGKILL.
    for _ in range(200):
        if not _alive(pid):
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"pid {pid} survived the process-group kill")


async def test_token_never_reaches_errors_or_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The fake echoes the token on stderr and in the CLI's error text.
    caplog.set_level(logging.DEBUG)
    with pytest.raises(ModelAuthError) as exc:
        await _complete(fake_cli(tmp_path, *_api_error(401, "authentication_failed"), exit_code=1))
    rendered = str(exc.value) + repr(exc.value) + repr(exc.value.__cause__) + caplog.text
    assert TOKEN not in rendered


def test_worst_case_budget_is_the_hard_call_timeout() -> None:
    # 3 attempts x 60 s + 20 s start-up/backoff, then SIGKILL and reap.
    assert CALL_TIMEOUT_S == 200
    assert WORST_CASE_S == 205


async def test_relative_home_gives_absolute_cli_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = fake_cli(tmp_path, result({"name": "rice", "kcal": 1}))
    monkeypatch.chdir(tmp_path)
    cli = FakeCli(
        ClaudeCliModelClient(cli.client._executable, SecretStr(TOKEN), Path("data/rel")),
        cli.record_file,
    )
    await _complete(cli)
    env: dict[str, str] = cli.record()["env"]
    for key in ("HOME", "CLAUDE_CONFIG_DIR", "TMPDIR"):
        assert Path(env[key]).is_absolute(), key
    assert env["CLAUDE_CONFIG_DIR"] == str((tmp_path / "data" / "rel").resolve())


async def test_concurrent_calls_run_one_after_the_other(tmp_path: Path) -> None:
    cli = fake_cli(tmp_path, result({"name": "rice", "kcal": 1}), sleep_s=0.2)
    await asyncio.gather(_complete(cli), _complete(cli))
    assert [kind for kind, _ in cli.spans()] == ["start", "end", "start", "end"]


async def test_stderr_logged_redacted_only_without_a_result(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    with pytest.raises(ModelAPIError) as exc:
        await _complete(fake_cli(tmp_path, raw="", exit_code=2))
    record = next(r for r in caplog.records if r.getMessage() == "model.cli_no_result")
    assert record.stderr == "stderr [REDACTED]\n"  # type: ignore[attr-defined]
    assert record.exit_code == 2  # type: ignore[attr-defined]
    assert TOKEN not in JsonFormatter(secrets=[TOKEN]).format(record)
    assert TOKEN not in caplog.text
    assert "stderr" not in str(exc.value)


async def test_stderr_not_logged_when_a_result_exists(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    await _complete(fake_cli(tmp_path, result({"name": "rice", "kcal": 1})))
    assert "model.cli_no_result" not in caplog.text
    assert "stderr" not in caplog.text


async def test_no_group_kill_after_a_normal_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kills: list[int] = []
    monkeypatch.setattr(model_mod, "_kill_group", lambda proc: kills.append(proc.pid))
    await _complete(fake_cli(tmp_path, result({"name": "rice", "kcal": 1})))
    assert kills == []
