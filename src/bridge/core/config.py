"""Configuration: secrets from the environment, routing from groups.yaml, validated at start."""

from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    SecretStr,
    StrictInt,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from bridge.core.model import PHOTO_BUDGET_S, WORST_CASE_S
from bridge.storage.core_repo import CORE_DB

DEFAULT_MODEL = "claude-sonnet-5-5"
# Photo budget (30 s) plus the model worst case (205 s), with headroom.
DEFAULT_MESSAGE_TIMEOUT_S = 270.0
_CORE_DB_FILES = frozenset(CORE_DB + suffix for suffix in ("", "-wal", "-shm", "-journal"))


class ConfigError(Exception):
    """Configuration is unusable; the message names the offending fields, never their values."""


def _strip(value: object) -> object:
    return value.strip() if isinstance(value, str) else value


# Stripped first, so a whitespace-only or newline-padded value cannot pass as a secret.
_Secret = Annotated[SecretStr, BeforeValidator(_strip), Field(min_length=1)]


class TelegramSettings(BaseSettings):
    """What a process needs to talk to Telegram, from the environment only (bridge-notify)."""

    model_config = SettingsConfigDict(extra="ignore", frozen=True)

    telegram_bot_token: _Secret
    bridge_data_dir: Path = Path("/data")
    bridge_config_file: Path = Path("config/groups.yaml")


class Settings(TelegramSettings):
    """Process settings read from the environment only, so secrets never live in a file."""

    # From `claude setup-token`; the bot calls the model through the Claude Code CLI with it.
    claude_code_oauth_token: _Secret


@dataclass(frozen=True)
class _Context:
    data_dir: Path
    handlers: Collection[str]


class CalorieSettings(BaseModel):
    """Options read by the calorie handler; ignored by other handlers."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # Starting target for a user's first message; their row keeps it afterwards.
    daily_target_kcal: int = Field(default=2000, ge=500, le=10000)
    # Long side of photos sent to the model; image input tokens grow with the pixel count.
    photo_max_side_px: int = Field(default=1568, ge=200, le=8000)
    # Estimates the model is less sure of get a clarifying question instead of a log entry.
    min_confidence: float = Field(default=0.5, ge=0, le=1)
    # Pending meals nobody pressed a button on are confirmed after this many minutes.
    auto_confirm_after_min: int = Field(default=30, ge=1, le=1440)
    # Daily recap time (HH:MM, group tz); null turns it off. Quoted in YAML: unquoted 21:00 is
    # read as the integer 1260 and rejected.
    recap_at: Annotated[str, Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")] | None = "21:00"


class Group(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    chat_id: int
    thread_id: int | None = None
    handler: str
    allowed_users: tuple[int, ...] = Field(min_length=1)
    model: str | None = None
    intents: tuple[str, ...] = ()
    db: Path | None = None
    tz: str = "UTC"
    calorie: CalorieSettings = CalorieSettings()

    @field_validator("handler")
    @classmethod
    def _handler_registered(cls, value: str, info: ValidationInfo) -> str:
        handlers = _ctx(info).handlers
        if value not in handlers:
            raise ValueError(f"unknown handler {value!r}; registered: {sorted(handlers)}")
        return value

    @field_validator("db")
    @classmethod
    def _db_under_data_dir(cls, value: Path | None, info: ValidationInfo) -> Path | None:
        if value is None:
            return None
        data_dir = _ctx(info).data_dir.resolve()
        resolved = (data_dir / value).resolve()
        if not resolved.is_relative_to(data_dir):
            raise ValueError(f"must be under {data_dir}")
        if resolved == data_dir:
            raise ValueError("must be a file, not the data dir itself")
        # SQLite sidecars count too: a handler writing them would corrupt core.db.
        if resolved.parent == data_dir and resolved.name in _CORE_DB_FILES:
            raise ValueError(f"{CORE_DB} is reserved for the bridge")
        return resolved

    @field_validator("tz")
    @classmethod
    def _tz_known(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown time zone {value!r}") from exc
        return value


class Limits(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    queue_size: int = Field(default=20, ge=1)
    # Covers the photo budget plus the model client's worst case (the CLI's hard call timeout),
    # so a slow call is not cancelled after it used quota.
    message_timeout_s: float = Field(
        default=DEFAULT_MESSAGE_TIMEOUT_S, ge=PHOTO_BUDGET_S + WORST_CASE_S
    )
    user_burst: int = Field(default=5, ge=1)
    user_per_minute: float = Field(default=6, gt=0)
    daily_model_calls: int = Field(default=200, ge=0)
    # Defaults to message_timeout_s so an in-flight call finishes instead of being replayed
    # (and billed twice); the service stop timeout must exceed it (README).
    shutdown_grace_s: float = Field(default=DEFAULT_MESSAGE_TIMEOUT_S, gt=0)

    @model_validator(mode="before")
    @classmethod
    def _grace_follows_timeout(cls, data: object) -> object:
        if isinstance(data, dict) and "shutdown_grace_s" not in data:
            timeout = data.get("message_timeout_s", DEFAULT_MESSAGE_TIMEOUT_S)
            return {**data, "shutdown_grace_s": timeout}
        return data


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    default_model: str = DEFAULT_MODEL
    admin_user_ids: tuple[int, ...] = ()
    # Operator alerts (docs/deploy-steamos.md); unset turns them off.
    # Strict: "-100…" or 1.0 would pass lax int parsing but notify.py's reader rejects them.
    admin_chat_id: StrictInt | None = None
    limits: Limits = Limits()
    groups: tuple[Group, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_routes(self) -> Self:
        counts = Counter((g.chat_id, g.thread_id) for g in self.groups)
        dupes = [route for route, n in counts.items() if n > 1]
        if dupes:
            raise ValueError(f"duplicate chat_id/thread_id: {dupes}")
        names = Counter(g.name for g in self.groups)
        if dupe_names := [n for n, c in names.items() if c > 1]:
            raise ValueError(f"duplicate group name: {dupe_names}")
        # Handler tables key rows by per-chat ids, so two groups must never share a file.
        dbs = Counter(g.db for g in self.groups if g.db is not None)
        if dupe_dbs := [str(p.name) for p, c in dbs.items() if c > 1]:
            raise ValueError(f"groups share a db file: {dupe_dbs}")
        # Alerts must not land in a family chat, and bot commands there would be ambiguous.
        if self.admin_chat_id in {g.chat_id for g in self.groups}:
            raise ValueError("admin_chat_id must not be a group's chat_id")
        return self

    def model_for(self, group: Group) -> str:
        return group.model or self.default_model


def _ctx(info: ValidationInfo) -> _Context:
    if not isinstance(info.context, _Context):
        raise TypeError("validate AppConfig through load_config()")
    return info.context


def format_validation_error(exc: ValidationError) -> str:
    # include_input=False keeps secret and user values out of the message.
    parts = []
    for err in exc.errors(include_input=False, include_url=False):
        loc = ".".join(str(p) for p in err["loc"]) or "<root>"
        parts.append(f"{loc}: {err['msg']}")
    return "; ".join(parts)


def _from_env[S: BaseSettings](cls: type[S]) -> S:
    try:
        return cls()
    except ValidationError as exc:
        raise ConfigError(f"environment: {format_validation_error(exc)}") from None


def load_settings() -> Settings:
    return _from_env(Settings)


def load_telegram_settings() -> TelegramSettings:
    return _from_env(TelegramSettings)


def load_config(path: Path, *, data_dir: Path, handlers: Collection[str]) -> AppConfig:
    try:
        raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"{path}: cannot read: {exc.strerror}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: invalid YAML: {exc}") from exc
    try:
        return AppConfig.model_validate(raw, context=_Context(data_dir, handlers))
    except ValidationError as exc:
        raise ConfigError(f"{path}: {format_validation_error(exc)}") from None
