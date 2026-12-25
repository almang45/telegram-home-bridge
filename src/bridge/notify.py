"""bridge-notify UNIT: tell the admin chat that a systemd unit failed.

Run by tg-bridge-notify@.service (OnFailure=) in a fresh container, so it works while the bridge
container is dead. Needs only TELEGRAM_BOT_TOKEN and groups.yaml's admin_chat_id, and reads
nothing else from groups.yaml: a config the bridge rejects (its most common failure) still alerts.
"""

import asyncio
import logging
import re
import sys
from pathlib import Path
from typing import Any

import yaml
from telegram import Bot
from telegram.error import TelegramError

from bridge.core.config import ConfigError, load_telegram_settings
from bridge.core.logging import configure_logging
from bridge.core.telegram_api import PtbTelegram
from bridge.core.updates import Reply

log = logging.getLogger(__name__)

# systemd unit names only: the argument ends up in a chat message.
_UNIT = re.compile(r"^[A-Za-z0-9@._:-]{1,128}$")
EXIT_FAILED = 1
EXIT_USAGE = 64
EXIT_CONFIG = 78


def failure_text(unit: str) -> str:
    return f"tg-bridge host: {unit} failed. Details: journalctl --user -u {unit}"


def admin_chat_id(path: Path) -> int | None:
    try:
        raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"{path}: cannot read: {exc.strerror}") from exc
    except yaml.YAMLError as exc:
        # Not the parser's message: it quotes the file, which holds the groups' chat ids.
        raise ConfigError(f"{path}: not valid YAML") from exc
    value = raw.get("admin_chat_id") if isinstance(raw, dict) else None
    if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
        raise ConfigError(f"{path}: admin_chat_id must be an integer")
    # Same rule as the bridge's config: never post ops messages into a family group.
    groups = raw.get("groups") if isinstance(raw, dict) else None
    # A list, not a set: a malformed chat_id may be unhashable, and the alert must still go out.
    chat_ids = (
        [g.get("chat_id") for g in groups if isinstance(g, dict)]
        if isinstance(groups, list)
        else []
    )
    if value is not None and value in chat_ids:
        raise ConfigError(f"{path}: admin_chat_id must not be a group's chat_id")
    return value


async def send(token: str, chat_id: int, text: str) -> None:
    async with Bot(token) as bot:
        await PtbTelegram(bot).send(chat_id, None, Reply(text))


def main(argv: list[str] | None = None) -> None:
    configure_logging()
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or not _UNIT.match(args[0]):
        log.critical("notify.usage", extra={"error": "expected one systemd unit name"})
        sys.exit(EXIT_USAGE)
    unit = args[0]
    try:
        settings = load_telegram_settings()
        chat_id = admin_chat_id(settings.bridge_config_file)
    except ConfigError as exc:
        log.critical("config invalid", extra={"error": str(exc)})
        sys.exit(EXIT_CONFIG)
    token = settings.telegram_bot_token.get_secret_value()
    configure_logging(secrets=(token,))
    if chat_id is None:
        log.warning("alerts.disabled", extra={"reason": "admin_chat_id not set", "unit": unit})
        return
    try:
        asyncio.run(send(token, chat_id, failure_text(unit)))
    except TelegramError as exc:
        log.error("notify.failed", extra={"unit": unit, "error": type(exc).__name__})
        sys.exit(EXIT_FAILED)
    log.info("notify.sent", extra={"unit": unit})
