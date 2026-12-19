"""Process entrypoint. Idles until SIGTERM/SIGINT; Telegram polling and handlers arrive in M1."""

import asyncio
import logging
import signal

from bridge.core.logging import configure_logging

log = logging.getLogger(__name__)


async def run(stop: asyncio.Event) -> None:
    log.info("bridge started")
    await stop.wait()
    log.info("bridge stopped")


async def serve() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await run(stop)


def main() -> None:
    configure_logging()
    asyncio.run(serve())
