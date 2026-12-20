from collections.abc import Iterator
from pathlib import Path

import pytest

from bridge.storage.core_repo import CoreRepository


@pytest.fixture
def core_repo(tmp_path: Path) -> Iterator[CoreRepository]:
    repo = CoreRepository.open(tmp_path)
    yield repo
    repo.close()
