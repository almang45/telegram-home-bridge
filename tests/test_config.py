import logging
from pathlib import Path
from typing import Any

import pytest
import yaml

from bridge import notify
from bridge.core.config import ConfigError, load_config, load_settings
from bridge.core.model import PHOTO_BUDGET_S, WORST_CASE_S
from bridge.handlers import REGISTRY
from bridge.handlers.base import HandlerDeps
from tests.fakes import FakeModelClient, FakeTelegram

EXAMPLE = Path(__file__).parent.parent / "config" / "groups.example.yaml"
HANDLERS = frozenset({"echo"})


def _group(**overrides: Any) -> dict[str, Any]:
    return {"name": "g", "chat_id": -1, "handler": "echo", "allowed_users": [1], **overrides}


def _load(tmp_path: Path, data: object) -> Any:
    path = tmp_path / "groups.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return load_config(path, data_dir=tmp_path, handlers=HANDLERS)


def test_example_config_is_valid(tmp_path: Path) -> None:
    config = load_config(EXAMPLE, data_dir=tmp_path, handlers=REGISTRY.keys())
    family, pantry = config.groups
    assert (family.handler, family.calorie.auto_confirm_after_min) == ("calorie", 30)
    # Every handler accepts its group, so the example also starts.
    for group in config.groups:
        REGISTRY[group.handler](
            HandlerDeps(group, config, FakeModelClient(), tmp_path, FakeTelegram())
        )
    assert pantry.db == (tmp_path / "pantry.db").resolve()
    assert config.admin_chat_id is None
    assert config.model_for(config.groups[0]) == "claude-sonnet-5-5"
    assert config.model_for(pantry) == "claude-haiku-5-5"


@pytest.mark.parametrize(
    ("data", "field"),
    [
        ({"groups": [_group(), _group(name="h")]}, "duplicate chat_id"),
        ({"groups": [_group(), _group(chat_id=-1, thread_id=None, name="h")]}, "duplicate"),
        ({"groups": [_group(handler="calorie")]}, "groups.0.handler"),
        ({"groups": [_group(db="../escape.db")]}, "groups.0.db"),
        ({"groups": [_group(db="/etc/x.db")]}, "groups.0.db"),
        ({"groups": [_group(db="core.db")]}, "groups.0.db"),
        ({"groups": [_group(db="sub/../core.db")]}, "groups.0.db"),
        ({"groups": [_group(db="core.db-wal")]}, "groups.0.db"),
        ({"groups": [_group(db=".")]}, "groups.0.db"),
        ({"groups": [_group(db="sub/..")]}, "groups.0.db"),
        ({"groups": [_group(tz="Mars/Olympus")]}, "groups.0.tz"),
        ({"groups": [_group(chat_id="abc")]}, "groups.0.chat_id"),
        ({"groups": [_group(allowed_users=[])]}, "groups.0.allowed_users"),
        ({"groups": [_group(typo=1)]}, "groups.0.typo"),
        ({"groups": []}, "groups"),
        ({"groups": [_group(), _group(chat_id=-2)]}, "duplicate group name"),
        (
            {"groups": [_group(db="a.db"), _group(name="h", chat_id=-2, db="sub/../a.db")]},
            "groups share a db file",
        ),
        ({"groups": [_group(calorie={"daily_target_kcal": 10})]}, "groups.0.calorie"),
        ({"groups": [_group(calorie={"typo": 1})]}, "groups.0.calorie.typo"),
        ({"groups": [_group()], "admin_chat_id": -1}, "admin_chat_id must not be"),
        ({"groups": [_group()], "admin_chat_id": "ops"}, "admin_chat_id"),
    ],
)
def test_invalid_config_names_the_field(tmp_path: Path, data: object, field: str) -> None:
    with pytest.raises(ConfigError, match=field.replace(".", r"\.")):
        _load(tmp_path, data)


def test_message_timeout_must_cover_model_worst_case(tmp_path: Path) -> None:
    config = _load(tmp_path, {"groups": [_group()]})
    # Headroom for one photo download before the model call.
    assert config.limits.message_timeout_s >= WORST_CASE_S + PHOTO_BUDGET_S
    floor = WORST_CASE_S + PHOTO_BUDGET_S
    ok = _load(tmp_path, {"limits": {"message_timeout_s": floor}, "groups": [_group()]})
    assert ok.limits.message_timeout_s == floor
    with pytest.raises(ConfigError, match=r"limits\.message_timeout_s"):
        _load(tmp_path, {"limits": {"message_timeout_s": floor - 0.5}, "groups": [_group()]})
    with pytest.raises(ConfigError, match=r"limits\.message_timeout_s"):
        _load(tmp_path, {"limits": {"message_timeout_s": 120}, "groups": [_group()]})


@pytest.mark.parametrize(
    ("limits", "grace"),
    [({}, 270), ({"message_timeout_s": 300}, 300), ({"shutdown_grace_s": 30}, 30)],
)
def test_shutdown_grace_defaults_to_message_timeout(
    tmp_path: Path, limits: dict[str, float], grace: float
) -> None:
    config = _load(tmp_path, {"limits": limits, "groups": [_group()]})
    assert config.limits.shutdown_grace_s == grace


def test_same_chat_different_threads_allowed(tmp_path: Path) -> None:
    config = _load(tmp_path, {"groups": [_group(thread_id=1), _group(name="h", thread_id=2)]})
    assert len(config.groups) == 2


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read"):
        load_config(tmp_path / "nope.yaml", data_dir=tmp_path, handlers=HANDLERS)


def test_invalid_yaml(tmp_path: Path) -> None:
    path = tmp_path / "groups.yaml"
    path.write_text("groups: [", encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid YAML"):
        load_config(path, data_dir=tmp_path, handlers=HANDLERS)


def test_missing_secret_names_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-fake")
    with pytest.raises(ConfigError, match="telegram_bot_token"):
        load_settings()


@pytest.mark.parametrize("value", ["", "   ", "\n\t"])
@pytest.mark.parametrize("name", ["TELEGRAM_BOT_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"])
def test_empty_secret_is_rejected(
    secrets_env: dict[str, str], monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError, match=name.lower()) as exc:
        load_settings()
    assert not any(value in str(exc.value) for value in secrets_env.values())


def test_secret_is_stripped(secrets_env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", " 123:abc\n")
    assert load_settings().telegram_bot_token.get_secret_value() == "123:abc"


def test_secrets_not_in_repr_or_logs(
    secrets_env: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    settings = load_settings()
    logging.getLogger("t").info("settings %s %r", settings, settings)
    rendered = repr(settings) + str(settings) + caplog.text + settings.model_dump_json()
    for name in ("TELEGRAM_BOT_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        assert secrets_env[name] not in rendered
    assert settings.telegram_bot_token.get_secret_value() == secrets_env["TELEGRAM_BOT_TOKEN"]


@pytest.mark.parametrize(
    ("value", "valid"), [(-4242, True), ("-4242", False), (True, False), (-4242.0, False)]
)
def test_bridge_and_notifier_agree_on_admin_chat_id(
    tmp_path: Path, value: object, valid: bool
) -> None:
    # Both read groups.yaml; a value only one accepts means alerts from only one of them.
    data = {"groups": [_group()], "admin_chat_id": value}
    if valid:
        assert _load(tmp_path, data).admin_chat_id == value
        assert notify.admin_chat_id(tmp_path / "groups.yaml") == value
        return
    with pytest.raises(ConfigError, match="admin_chat_id"):
        _load(tmp_path, data)
    with pytest.raises(ConfigError, match="admin_chat_id"):
        notify.admin_chat_id(tmp_path / "groups.yaml")
