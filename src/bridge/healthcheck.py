"""Container healthcheck: exit 0 when the poll loop's heartbeat is fresh and /data is writable."""

import logging
import os
import sys
import tempfile
import time
from pathlib import Path

from bridge.core.logging import configure_logging

log = logging.getLogger(__name__)

DEFAULT_HEARTBEAT = "/tmp/bridge-heartbeat"  # noqa: S108  # tmpfs under --read-only, private to the container
DEFAULT_MAX_AGE_S = 90.0


def data_dir() -> Path:
    return Path(os.environ.get("BRIDGE_DATA_DIR", "/data"))


def heartbeat_file() -> Path:
    return Path(os.environ.get("BRIDGE_HEARTBEAT_FILE", DEFAULT_HEARTBEAT))


def max_age_s() -> float:
    return float(os.environ.get("BRIDGE_HEARTBEAT_MAX_AGE_S", DEFAULT_MAX_AGE_S))


def check(path: Path) -> bool:
    try:
        with tempfile.TemporaryFile(dir=path):
            pass
    except OSError as exc:
        log.error("data dir not writable: %s: %s", path, exc)
        return False
    return True


def heartbeat_fresh(path: Path, max_age: float, now: float | None = None) -> bool:
    try:
        age = (time.time() if now is None else now) - path.stat().st_mtime
    except OSError as exc:
        log.error("heartbeat missing: %s: %s", path, exc.strerror)
        return False
    if age > max_age:
        log.error("heartbeat stale", extra={"age_s": round(age, 1), "max_age_s": max_age})
        return False
    return True


def main() -> None:
    configure_logging()
    healthy = heartbeat_fresh(heartbeat_file(), max_age_s()) and check(data_dir())
    sys.exit(0 if healthy else 1)


if __name__ == "__main__":
    main()
