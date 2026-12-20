"""Process entrypoint: validate config, open storage, then idle until SIGTERM/SIGINT."""

import asyncio
import logging
import signal
import sys

from bridge.core.config import AppConfig, ConfigError, Settings, load_config, load_settings
from bridge.core.logging import configure_logging
from bridge.storage.core_repo import CoreRepository
from bridge.storage.db import MigrationError

log = logging.getLogger(__name__)

# sysexits EX_CONFIG, so systemd and operators can tell bad config from a crash.
EXIT_CONFIG = 78
# shortcut: fixed until the handler registry lands (#10); then derived from it.
KNOWN_HANDLERS = frozenset({"echo"})


async def run(stop: asyncio.Event) -> None:
    log.info("bridge started")
    await stop.wait()
    log.info("bridge stopped")


async def serve(settings: Settings, config: AppConfig) -> None:
    repo = CoreRepository.open(settings.bridge_data_dir)
    try:
        log.info("config loaded", extra={"groups": len(config.groups)})
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        await run(stop)
    finally:
        repo.close()


def load() -> tuple[Settings, AppConfig]:
    settings = load_settings()
    config = load_config(
        settings.bridge_config_file, data_dir=settings.bridge_data_dir, handlers=KNOWN_HANDLERS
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
            settings.anthropic_api_key.get_secret_value(),
        )
    )
    try:
        asyncio.run(serve(settings, config))
    except MigrationError as exc:
        log.critical("migration failed", extra={"error": str(exc)})
        sys.exit(1)
