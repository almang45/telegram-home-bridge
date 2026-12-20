import asyncio
import signal
from collections.abc import Callable

import pytest

from bridge import main as bridge_main


async def test_run_returns_when_stopped() -> None:
    stop = asyncio.Event()
    stop.set()
    await asyncio.wait_for(bridge_main.run(stop), timeout=1)


async def test_serve_stops_on_sigterm(monkeypatch: pytest.MonkeyPatch) -> None:
    # Fire the registered handler instead of signalling pytest, so a regression can't kill the run.
    loop = asyncio.get_running_loop()
    handlers: dict[int, Callable[[], object]] = {}

    def capture(sig: int, callback: Callable[[], object]) -> None:
        handlers[sig] = callback
        if sig == signal.SIGTERM:
            loop.call_soon(callback)

    monkeypatch.setattr(loop, "add_signal_handler", capture)
    await asyncio.wait_for(bridge_main.serve(), timeout=2)
    assert set(handlers) == {signal.SIGTERM, signal.SIGINT}


def test_main_runs_serve(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[bool] = []

    async def fake_serve() -> None:
        called.append(True)

    monkeypatch.setattr(bridge_main, "serve", fake_serve)
    bridge_main.main()
    assert called == [True]
