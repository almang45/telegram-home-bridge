"""Single gateway to the model via the Claude Code CLI: validated Pydantic objects or typed errors.

The CLI runs on the owner's subscription (CLAUDE_CODE_OAUTH_TOKEN). It is isolated from any
user config: own CLAUDE_CONFIG_DIR, no settings sources, no MCP, no tools, no saved session.
Prompt, caption, images and model output are never logged; only model, exit code, duration and
the error class are.
"""

import asyncio
import base64
import json
import logging
import os
import signal
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError

log = logging.getLogger(__name__)

# One API attempt inside the CLI (API_TIMEOUT_MS), and how often the CLI retries it.
API_ATTEMPT_TIMEOUT_S = 60
CLI_MAX_RETRIES = 2
# CLI start-up (~1-3 s) plus its retry backoff, which is not documented.
STARTUP_AND_BACKOFF_S = 20.0
# Hard wall clock per call: the process group is killed at this point, so any extra CLI retry
# (structured-output re-asks, 401 refresh) is cut off here rather than stretching the call.
CALL_TIMEOUT_S = (CLI_MAX_RETRIES + 1) * API_ATTEMPT_TIMEOUT_S + STARTUP_AND_BACKOFF_S
# SIGKILL and reaping the process after the timeout.
KILL_REAP_S = 5.0
# Longest one complete() can take; the per-message timeout must not be shorter.
WORST_CASE_S = CALL_TIMEOUT_S + KILL_REAP_S
# Download and decode of all photos of one message together, before its model call.
PHOTO_BUDGET_S = 30.0
# stream-json without --replay-user-messages never echoes the images; a few KiB is normal.
MAX_STDOUT_BYTES = 1 << 20
# Kept only to log why the CLI gave no result (e.g. a bad flag after an upgrade).
MAX_STDERR_BYTES = 4096

_AUTH_STATUSES = frozenset({401, 403})
_RATE_LIMIT_STATUS = 429
_AUTH_ERRORS = frozenset({"authentication_failed"})
_QUOTA_ERRORS = frozenset({"rate_limit", "billing_error"})

MediaType = Literal["image/jpeg", "image/png", "image/gif", "image/webp"]


class ModelError(Exception):
    """Base for every failure of a model call; callers never get partial data."""


class ModelAPIError(ModelError):
    """The CLI could not run or the API returned an error after the CLI's retries."""


class ModelAuthError(ModelAPIError):
    """The OAuth token was rejected or missing; run `claude setup-token` again."""


class ModelQuotaError(ModelAPIError):
    """The subscription's usage limit or rate limit was hit."""


class ModelTimeoutError(ModelError):
    """The call exceeded CALL_TIMEOUT_S; the CLI process group was killed."""


class RefusalError(ModelError):
    def __init__(self, category: str | None) -> None:
        super().__init__(f"model refused (category={category})")
        self.category = category


class MaxTokensError(ModelError):
    """Output hit the token limit, so the JSON is truncated."""


class SchemaMismatchError(ModelError):
    """The response did not validate against the requested schema."""


@dataclass(frozen=True)
class Image:
    media_type: MediaType
    data: bytes


class ModelClient(Protocol):
    async def complete[T: BaseModel](
        self,
        schema: type[T],
        *,
        model: str,
        system: str,
        prompt: str,
        images: Sequence[Image] = (),
    ) -> T: ...


class _CliResult(BaseModel):
    """The final `result` line of the CLI's stream-json output; extra fields are ignored."""

    model_config = ConfigDict(extra="ignore")

    type: Literal["result"]
    subtype: str
    is_error: bool
    stop_reason: str | None = None
    api_error_status: int | None = None
    structured_output: Any = None


@dataclass(frozen=True)
class _Run:
    result: _CliResult | None
    error_codes: frozenset[str]
    rate_limited: bool
    stderr: bytes = b""


class ClaudeCliModelClient:
    def __init__(self, executable: Path, token: SecretStr, home: Path) -> None:
        self._executable = executable
        self._token = token
        # Absolute: the CLI runs with cwd=work, so a relative BRIDGE_DATA_DIR would point elsewhere.
        self._home = home.resolve()
        self._workdir = self._home / "work"
        self._tmpdir = self._home / "tmp"
        for path in (self._home, self._workdir, self._tmpdir):
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        # One CLI at a time: concurrent runs would share CLAUDE_CONFIG_DIR (.claude.json writes).
        # The wait counts against the caller's message timeout, not CALL_TIMEOUT_S.
        self._one_at_a_time = asyncio.Lock()

    async def complete[T: BaseModel](
        self,
        schema: type[T],
        *,
        model: str,
        system: str,
        prompt: str,
        images: Sequence[Image] = (),
    ) -> T:
        started = time.monotonic()
        try:
            async with self._one_at_a_time:
                exit_code, run = await self._run(
                    self.argv(model, system, schema), _stdin_message(prompt, images)
                )
            if run.result is None:
                # Only here: without a result line stderr is the sole clue. Never in the exception.
                log.warning(
                    "model.cli_no_result",
                    extra={"exit_code": exit_code, "stderr": self._redacted(run.stderr)},
                )
            value = _validated(schema, exit_code, run)
        except ModelError as exc:
            log.error(
                "model.call_failed",
                extra={"model": model, "error": type(exc).__name__, "duration_ms": _ms(started)},
            )
            raise
        log.info(
            "model.call",
            extra={"model": model, "exit_code": exit_code, "duration_ms": _ms(started)},
        )
        return value

    def argv(self, model: str, system: str, schema: type[BaseModel]) -> list[str]:
        return [
            str(self._executable),
            "--print",
            # stream-json input carries base64 image blocks on stdin, so nothing touches disk;
            # the CLI requires stream-json output (and --verbose) with it.
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            "--model",
            model,
            "--system-prompt",
            system,
            "--json-schema",
            json.dumps(schema.model_json_schema(), separators=(",", ":")),
            "--tools",
            "",
            "--strict-mcp-config",
            "--setting-sources",
            "",
            "--no-session-persistence",
            "--disable-slash-commands",
            "--safe-mode",
        ]

    def env(self) -> dict[str, str]:
        # Built from scratch: the bot's own secrets (TELEGRAM_BOT_TOKEN) and any ANTHROPIC_*
        # variable, which would outrank the OAuth token, never reach the CLI.
        return {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "HOME": str(self._home),
            "CLAUDE_CONFIG_DIR": str(self._home),
            "TMPDIR": str(self._tmpdir),
            "CLAUDE_CODE_OAUTH_TOKEN": self._token.get_secret_value(),
            "API_TIMEOUT_MS": str(API_ATTEMPT_TIMEOUT_S * 1000),
            "CLAUDE_CODE_MAX_RETRIES": str(CLI_MAX_RETRIES),
            "DISABLE_AUTOUPDATER": "1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        }

    def _redacted(self, data: bytes) -> str:
        # The JSON log formatter redacts too; this also covers handlers without it.
        text = data.decode("utf-8", errors="replace")
        return text.replace(self._token.get_secret_value(), "[REDACTED]")

    async def _run(self, argv: list[str], stdin: bytes) -> tuple[int, _Run]:
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self._workdir,
                env=self.env(),
                # Own process group, so a timeout or cancel kills the CLI and anything it spawned.
                start_new_session=True,
            )
        except OSError as exc:
            raise ModelAPIError(f"cannot start claude CLI: {type(exc).__name__}") from None
        try:
            async with asyncio.timeout(CALL_TIMEOUT_S):
                stdout, stderr, _ = await asyncio.gather(
                    _read_capped(proc), _read_head(proc), _feed(proc, stdin)
                )
                exit_code = await proc.wait()
        except TimeoutError:
            raise ModelTimeoutError(f"claude CLI exceeded {CALL_TIMEOUT_S:.0f} s") from None
        finally:
            if proc.returncode is None:
                _kill_group(proc)
                await proc.wait()
        return exit_code, replace(_parse(stdout), stderr=stderr)


async def _feed(proc: asyncio.subprocess.Process, data: bytes) -> None:
    assert proc.stdin is not None  # noqa: S101 - stdin=PIPE above
    try:
        proc.stdin.write(data)
        await proc.stdin.drain()
        proc.stdin.close()
    except (BrokenPipeError, ConnectionResetError):
        # The CLI exited before reading its input; the exit code and result report why.
        return


async def _read_capped(proc: asyncio.subprocess.Process) -> bytes:
    assert proc.stdout is not None  # noqa: S101 - stdout=PIPE above
    out = bytearray()
    while chunk := await proc.stdout.read(65536):
        out += chunk
        if len(out) > MAX_STDOUT_BYTES:
            raise SchemaMismatchError(f"claude CLI output exceeded {MAX_STDOUT_BYTES} bytes")
    return bytes(out)


async def _read_head(proc: asyncio.subprocess.Process) -> bytes:
    assert proc.stderr is not None  # noqa: S101 - stderr=PIPE above
    head = await proc.stderr.read(MAX_STDERR_BYTES)
    # Drain the rest so a chatty CLI never blocks on a full pipe.
    while await proc.stderr.read(65536):
        pass
    return head


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        # The CLI exited between the returncode check and the kill.
        return


def _stdin_message(prompt: str, images: Sequence[Image]) -> bytes:
    blocks: list[dict[str, Any]] = [
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": img.media_type,
                "data": base64.standard_b64encode(img.data).decode("ascii"),
            },
        }
        for img in images
    ]
    blocks.append({"type": "text", "text": prompt})
    message = {
        "type": "user",
        "message": {"role": "user", "content": blocks},
        "parent_tool_use_id": None,
    }
    return json.dumps(message).encode() + b"\n"


def _parse(stdout: bytes) -> _Run:
    result: _CliResult | None = None
    errors: set[str] = set()
    rate_limited = False
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            # Not an event (e.g. a CLI warning); the result line alone decides the outcome.
            continue
        if not isinstance(event, dict):
            continue
        match event.get("type"):
            case "result":
                try:
                    result = _CliResult.model_validate(event)
                except ValidationError:
                    raise SchemaMismatchError("claude CLI result line is malformed") from None
            case "assistant" if isinstance(event.get("error"), str):
                errors.add(event["error"])
            case "rate_limit_event":
                info = event.get("rate_limit_info")
                rate_limited |= isinstance(info, dict) and info.get("status") == "rejected"
    return _Run(result, frozenset(errors), rate_limited)


def _validated[T: BaseModel](schema: type[T], exit_code: int, run: _Run) -> T:
    # Error messages carry status codes only: CLI text may echo the request.
    res = run.result
    if res is None:
        raise ModelAPIError(f"claude CLI exited {exit_code} without a result")
    if res.is_error or res.subtype != "success":
        status = res.api_error_status
        if status in _AUTH_STATUSES or run.error_codes & _AUTH_ERRORS:
            raise ModelAuthError(f"claude CLI auth failed (status={status})")
        if status == _RATE_LIMIT_STATUS or run.rate_limited or run.error_codes & _QUOTA_ERRORS:
            raise ModelQuotaError(f"claude CLI quota or rate limit (status={status})")
        if res.subtype == "error_max_structured_output_retries":
            raise SchemaMismatchError(f"no valid {schema.__name__} after CLI retries")
        raise ModelAPIError(f"claude CLI failed (subtype={res.subtype}, status={status})")
    if exit_code != 0:
        raise ModelAPIError(f"claude CLI exited {exit_code} after a success result")
    if res.stop_reason == "refusal":
        raise RefusalError(None)
    if res.stop_reason == "max_tokens":
        raise MaxTokensError("output truncated at the token limit")
    if res.structured_output is None:
        raise SchemaMismatchError(f"no structured output for {schema.__name__}")
    try:
        # Re-validated here: the CLI's own schema check is not the trust boundary.
        return schema.model_validate(res.structured_output)
    except ValidationError as exc:
        # Error locations only: the model output may echo user content.
        locs = sorted({".".join(map(str, e["loc"])) or "<root>" for e in exc.errors()})
        raise SchemaMismatchError(f"response does not match {schema.__name__}: {locs}") from None


def _ms(started: float) -> int:
    return round((time.monotonic() - started) * 1000)
