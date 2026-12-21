"""bridge-notify UNIT: tell the admin chat that a systemd unit failed.

Run by tg-bridge-notify@.service (OnFailure=) in a fresh container, so it works while the bridge
container is dead. Needs only TELEGRAM_BOT_TOKEN and groups.yaml's admin_chat_id.
"""

import asyncio
import logging
import re
import sys

from telegram import Bot
from telegram.error import TelegramError

from bridge.core.config import ConfigError, load_config, load_telegram_settings
from bridge.core.logging import configure_logging
from bridge.core.telegram_api import PtbTelegram
from bridge.core.updates import Reply
from bridge.handlers import REGISTRY

log = logging.getLogger(__name__)

# systemd unit names only: the argument ends up in a chat message.
_UNIT = re.compile(r"^[A-Za-z0-9@._:-]{1,128}$")
EXIT_FAILED = 1
EXIT_USAGE = 64
EXIT_CONFIG = 78


def failure_text(unit: str) -> str:
    return f"tg-bridge host: {unit} failed. Details: journalctl --user -u {unit}"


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
        config = load_config(
            settings.bridge_config_file, data_dir=settings.bridge_data_dir, handlers=REGISTRY.keys()
        )
    except ConfigError as exc:
        log.critical("config invalid", extra={"error": str(exc)})
        sys.exit(EXIT_CONFIG)
    token = settings.telegram_bot_token.get_secret_value()
    configure_logging(secrets=(token,))
    if config.admin_chat_id is None:
        log.warning("alerts.disabled", extra={"reason": "admin_chat_id not set", "unit": unit})
        return
    try:
        asyncio.run(send(token, config.admin_chat_id, failure_text(unit)))
    except TelegramError as exc:
        log.error("notify.failed", extra={"unit": unit, "error": type(exc).__name__})
        sys.exit(EXIT_FAILED)
    log.info("notify.sent", extra={"unit": unit})
