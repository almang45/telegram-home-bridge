from collections.abc import Iterator
from pathlib import Path

import pytest

from bridge.storage.core_repo import CoreRepository


@pytest.fixture
def core_repo(tmp_path: Path) -> Iterator[CoreRepository]:
    repo = CoreRepository.open(tmp_path)
    yield repo
    repo.close()


@pytest.fixture
def secrets_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, str]:
    env = {
        "TELEGRAM_BOT_TOKEN": "123456:fake-telegram-token-for-tests",
        "ANTHROPIC_API_KEY": "sk-ant-fake-key-for-tests",
        "BRIDGE_DATA_DIR": str(tmp_path),
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return env
