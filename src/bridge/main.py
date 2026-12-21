"""Process entrypoint: validate config, open storage, poll Telegram until SIGTERM/SIGINT."""

import asyncio
import logging
import shutil
import signal
import sys
from pathlib import Path

from telegram import Bot
from telegram.error import InvalidToken

from bridge.core.bridge import Bridge
from bridge.core.config import AppConfig, ConfigError, Settings, load_config, load_settings
from bridge.core.logging import configure_logging
from bridge.core.model import ClaudeCliModelClient, ModelClient
from bridge.core.poller import Poller
from bridge.core.router import Router
from bridge.core.telegram_api import PtbTelegram, TelegramAPI
from bridge.handlers import REGISTRY
from bridge.healthcheck import heartbeat_file
from bridge.storage.core_repo import CoreRepository

log = logging.getLogger(__name__)

# sysexits EX_CONFIG, so systemd and operators can tell bad config from a crash.
EXIT_CONFIG = 78
EXIT_RUNTIME = 1
PROCESSED_RETENTION_DAYS = 7
# The CLI's config dir and HOME, kept apart from any user's Claude Code config.
CLAUDE_HOME = "claude"


async def run(
    settings: Settings,
    config: AppConfig,
    telegram: TelegramAPI,
    model: ModelClient,
    stop: asyncio.Event,
) -> None:
    repo = CoreRepository.open(settings.bridge_data_dir)
    try:
        repo.prune_processed(PROCESSED_RETENTION_DAYS)
        router = Router.build(
            config,
            REGISTRY,
            model,
            repo,
            settings.bridge_data_dir,
            files=telegram,
            bot_username=telegram.bot_username,
        )
        bridge = Bridge(telegram, router, repo, config)
        if not bridge.alerts.enabled:
            log.info("alerts.disabled", extra={"reason": "admin_chat_id not set"})
        await bridge.register_commands()
        bridge.start_jobs()
        log.info("bridge started", extra={"groups": len(config.groups)})
        try:
            await Poller(telegram, bridge, repo, heartbeat_file()).run(stop)
        finally:
            # Stop taking updates first, then let in-flight messages finish before closing the DB.
            await bridge.drain(config.limits.shutdown_grace_s)
    finally:
        repo.close()
        log.info("bridge stopped")


async def serve(settings: Settings, config: AppConfig, claude: Path) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    bot = Bot(settings.telegram_bot_token.get_secret_value())
    model = ClaudeCliModelClient(
        claude, settings.claude_code_oauth_token, settings.bridge_data_dir / CLAUDE_HOME
    )
    async with bot:
        await run(settings, config, PtbTelegram(bot), model, stop)


def load() -> tuple[Settings, AppConfig]:
    settings = load_settings()
    config = load_config(
        settings.bridge_config_file, data_dir=settings.bridge_data_dir, handlers=REGISTRY.keys()
    )
    return settings, config


def main() -> None:
    configure_logging()
    try:
        settings, config = load()
    except ConfigError as exc:
        log.critical("config invalid", extra={"error": str(exc)})
        sys.exit(EXIT_CONFIG)
    configure_logging(
        secrets=(
            settings.telegram_bot_token.get_secret_value(),
            settings.claude_code_oauth_token.get_secret_value(),
        )
    )
    claude = shutil.which("claude")
    if claude is None:
        log.critical("config invalid", extra={"error": "claude CLI not found on PATH"})
        sys.exit(EXIT_CONFIG)
    try:
        asyncio.run(serve(settings, config, Path(claude)))
    except ConfigError as exc:
        # Handlers validate their own options while the router is built.
        log.critical("config invalid", extra={"error": str(exc)})
        sys.exit(EXIT_CONFIG)
    except InvalidToken:
        log.critical("config invalid", extra={"error": "TELEGRAM_BOT_TOKEN rejected by Telegram"})
        sys.exit(EXIT_CONFIG)
    except Exception:
        log.exception("bridge crashed")
        sys.exit(EXIT_RUNTIME)
