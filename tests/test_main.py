import asyncio
import os
import signal

import pytest

from bridge import main as bridge_main


async def test_run_returns_when_stopped() -> None:
    stop = asyncio.Event()
    stop.set()
    await asyncio.wait_for(bridge_main.run(stop), timeout=1)


async def test_serve_stops_on_sigterm() -> None:
    asyncio.get_running_loop().call_later(0.05, os.kill, os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(bridge_main.serve(), timeout=2)


def test_main_runs_serve(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[bool] = []

    async def fake_serve() -> None:
        called.append(True)

    monkeypatch.setattr(bridge_main, "serve", fake_serve)
    bridge_main.main()
    assert called == [True]
