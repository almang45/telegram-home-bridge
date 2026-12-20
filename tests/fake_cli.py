"""A fake `claude` executable: a real subprocess with scripted stream-json output, no network."""

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from bridge.core.model import ClaudeCliModelClient

TOKEN = "sk-ant-oat01-fake-oauth-token-for-tests"

_SCRIPT = """#!{python}
import json, os, subprocess, sys, time
record = {{"argv": sys.argv[1:], "env": dict(os.environ), "cwd": os.getcwd()}}
if {spawn_child}:
    child = subprocess.Popen(["sleep", "300"])
    record["child_pid"] = child.pid
record["pid"] = os.getpid()
with open({record!r} + ".spans", "a") as f:
    f.write(f"start {{time.monotonic()}}\\n")
def save():
    with open({record!r} + ".tmp", "w") as f:
        json.dump(record, f)
    os.replace({record!r} + ".tmp", {record!r})
save()
record["stdin"] = sys.stdin.read() if {read_stdin} else ""
save()
sys.stderr.write("stderr " + os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "") + "\\n")
sys.stdout.write({stdout!r})
sys.stdout.flush()
time.sleep({sleep_s})
with open({record!r} + ".spans", "a") as f:
    f.write(f"end {{time.monotonic()}}\\n")
sys.exit({exit_code})
"""


@dataclass(frozen=True)
class FakeCli:
    client: ClaudeCliModelClient
    record_file: Path

    def spans(self) -> list[tuple[str, float]]:
        lines = Path(f"{self.record_file}.spans").read_text(encoding="utf-8").split()
        return [(lines[i], float(lines[i + 1])) for i in range(0, len(lines), 2)]

    def record(self) -> dict[str, Any]:
        data: dict[str, Any] = json.loads(self.record_file.read_text(encoding="utf-8"))
        return data


def result(structured_output: Any = None, **overrides: Any) -> dict[str, Any]:
    event = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "stop_reason": "tool_use",
        "api_error_status": None,
        "result": json.dumps(structured_output),
        "num_turns": 2,
    }
    if structured_output is not None:
        event["structured_output"] = structured_output
    return event | overrides


def fake_cli(
    tmp_path: Path,
    *events: dict[str, Any],
    raw: str = "",
    exit_code: int = 0,
    sleep_s: float = 0,
    spawn_child: bool = False,
    read_stdin: bool = True,
) -> FakeCli:
    exe = tmp_path / "bin" / "claude"
    exe.parent.mkdir(exist_ok=True)
    record = tmp_path / "call.json"
    stdout = raw + "".join(json.dumps(e) + "\n" for e in events)
    exe.write_text(
        _SCRIPT.format(
            python=sys.executable,
            record=str(record),
            spawn_child=spawn_child,
            read_stdin=read_stdin,
            stdout=stdout,
            sleep_s=sleep_s,
            exit_code=exit_code,
        ),
        encoding="utf-8",
    )
    exe.chmod(0o755)
    client = ClaudeCliModelClient(exe, SecretStr(TOKEN), tmp_path / "data" / "claude")
    return FakeCli(client, record)
