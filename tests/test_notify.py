from pathlib import Path

import pytest
import yaml
from telegram.error import NetworkError

from bridge import notify

ADMIN = -4242


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[tuple[str, int, str]]:
    # Only the Telegram token: the notifier must not need the Claude token.
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:fake-telegram-token-for-tests")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setenv("BRIDGE_DATA_DIR", str(tmp_path))
    _config(monkeypatch, tmp_path, ADMIN)
    calls: list[tuple[str, int, str]] = []

    async def fake_send(token: str, chat_id: int, text: str) -> None:
        calls.append((token, chat_id, text))

    monkeypatch.setattr(notify, "send", fake_send)
    return calls


def _config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, admin: int | None) -> None:
    group = {"name": "g", "chat_id": -1, "handler": "echo", "allowed_users": [1]}
    data: dict[str, object] = {"groups": [group]}
    if admin is not None:
        data["admin_chat_id"] = admin
    path = tmp_path / "groups.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv("BRIDGE_CONFIG_FILE", str(path))


def test_sends_the_failed_unit_to_the_admin_chat(sent: list[tuple[str, int, str]]) -> None:
    notify.main(["tg-bridge-backup.service"])
    [(token, chat_id, text)] = sent
    assert (token, chat_id) == ("123456:fake-telegram-token-for-tests", ADMIN)
    assert "tg-bridge-backup.service failed" in text


@pytest.mark.parametrize("args", [[], ["a", "b"], ["x; rm -rf /"], ["a" * 200]])
def test_rejects_anything_but_one_unit_name(
    sent: list[tuple[str, int, str]], args: list[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        notify.main(args)
    assert exc.value.code == notify.EXIT_USAGE
    assert sent == []


def test_without_admin_chat_logs_and_sends_nothing(
    sent: list[tuple[str, int, str]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _config(monkeypatch, tmp_path, None)
    notify.main(["tg-bridge.service"])
    assert sent == []
    assert '"event": "alerts.disabled"' in capsys.readouterr().out


def test_send_failure_fails_the_unit(monkeypatch: pytest.MonkeyPatch, sent: object) -> None:
    async def down(token: str, chat_id: int, text: str) -> None:
        raise NetworkError("down")

    monkeypatch.setattr(notify, "send", down)
    with pytest.raises(SystemExit) as exc:
        notify.main(["tg-bridge.service"])
    assert exc.value.code == notify.EXIT_FAILED


def test_missing_token_exits_78(monkeypatch: pytest.MonkeyPatch, sent: object) -> None:
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    with pytest.raises(SystemExit) as exc:
        notify.main(["tg-bridge.service"])
    assert exc.value.code == notify.EXIT_CONFIG


@pytest.mark.parametrize(
    "groups",
    [
        [{"name": "g", "chat_id": -1, "handler": "no-such-handler", "allowed_users": [1]}],
        [{"name": "g", "chat_id": [-1]}],
        "not a list",
    ],
)
def test_a_config_the_bridge_rejects_still_alerts(
    sent: list[tuple[str, int, str]], tmp_path: Path, groups: object
) -> None:
    path = tmp_path / "groups.yaml"
    path.write_text(yaml.safe_dump({"admin_chat_id": ADMIN, "groups": groups}), encoding="utf-8")
    notify.main(["tg-bridge.service"])
    assert [chat_id for _, chat_id, _ in sent] == [ADMIN]


@pytest.mark.parametrize(
    "content", ["admin_chat_id: [unclosed\n", "admin_chat_id: abc\n", "admin_chat_id: true\n"]
)
def test_unusable_admin_chat_id_exits_78(
    sent: list[tuple[str, int, str]], tmp_path: Path, content: str
) -> None:
    (tmp_path / "groups.yaml").write_text(content, encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        notify.main(["tg-bridge.service"])
    assert exc.value.code == notify.EXIT_CONFIG
    assert sent == []


def test_admin_chat_that_is_a_group_exits_78(
    sent: list[tuple[str, int, str]], tmp_path: Path
) -> None:
    groups = [{"name": "fam", "chat_id": ADMIN}]
    (tmp_path / "groups.yaml").write_text(
        yaml.safe_dump({"admin_chat_id": ADMIN, "groups": groups}), encoding="utf-8"
    )
    with pytest.raises(SystemExit) as exc:
        notify.main(["tg-bridge.service"])
    assert exc.value.code == notify.EXIT_CONFIG
    assert sent == []
