"""Container healthcheck: exit 0 when the data directory is writable.

shortcut: only checks the data volume; add a bot liveness signal once polling exists (M1).
"""

import logging
import os
import sys
import tempfile
from pathlib import Path

from bridge.core.logging import configure_logging

log = logging.getLogger(__name__)


def data_dir() -> Path:
    return Path(os.environ.get("BRIDGE_DATA_DIR", "/data"))


def check(path: Path) -> bool:
    try:
        with tempfile.TemporaryFile(dir=path):
            pass
    except OSError as exc:
        log.error("data dir not writable: %s: %s", path, exc)
        return False
    return True


def main() -> None:
    configure_logging()
    sys.exit(0 if check(data_dir()) else 1)
