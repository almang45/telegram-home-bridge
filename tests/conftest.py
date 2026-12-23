import socket
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from bridge.storage.core_repo import CORE_DB, CORE_MIGRATIONS, CoreRepository
from tests.next_release import prepare_schema

_INET = (socket.AF_INET, socket.AF_INET6)
_LOCAL_HOSTS = (None, "localhost", "127.0.0.1", "::1")


class NetworkBlockedError(RuntimeError):
    pass


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    # The suite must never reach the model or Telegram APIs; any TCP connect fails loudly.
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def guard(sock: socket.socket, address: Any) -> None:
        if sock.family in _INET:
            raise NetworkBlockedError(f"network access in tests: {address!r}")

    def connect(sock: socket.socket, address: Any) -> None:
        guard(sock, address)
        real_connect(sock, address)

    def connect_ex(sock: socket.socket, address: Any) -> int:
        guard(sock, address)
        return real_connect_ex(sock, address)

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host not in _LOCAL_HOSTS:
            raise NetworkBlockedError(f"DNS lookup in tests: {host!r}")
        return real_getaddrinfo(host, *args, **kwargs)

    real_getaddrinfo = socket.getaddrinfo
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)


@pytest.fixture(params=["current", "next_release"])
def schema(request: pytest.FixtureRequest) -> str:
    """Repository tests run on this release's schema and on the next release's (rollback)."""
    return str(request.param)


@pytest.fixture
def core_repo(tmp_path: Path, schema: str) -> Iterator[CoreRepository]:
    prepare_schema(tmp_path / CORE_DB, CORE_MIGRATIONS, schema)
    repo = CoreRepository.open(tmp_path)
    yield repo
    repo.close()


@pytest.fixture
def secrets_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, str]:
    env = {
        "TELEGRAM_BOT_TOKEN": "123456:fake-telegram-token-for-tests",
        "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-fake-token-for-tests",
        "BRIDGE_DATA_DIR": str(tmp_path),
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return env
