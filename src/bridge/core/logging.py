"""Structured JSON logging to stdout, so the container runtime's journal can parse it.

Never pass message text, captions, photos, tokens or keys to a logger: log ids and metadata only.
"""

import json
import logging
import sys
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

# Always emitted (null when unknown) so journald queries can filter on a stable shape.
FIXED_FIELDS = ("chat_id", "user_id", "update_id", "handler", "correlation_id")

_context: ContextVar[dict[str, object] | None] = ContextVar("log_context", default=None)
_RECORD_ATTRS = frozenset(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {"message"}
_REDACTED = "[REDACTED]"
# Telegram's client logs request URLs, which embed the bot token.
_NOISY_LOGGERS = ("httpx", "httpx2", "httpcore", "httpcore2", "telegram", "anthropic")


@contextmanager
def log_context(**fields: object) -> Iterator[None]:
    """Bind fields to every log record emitted in this task until the block exits."""
    token = _context.set({**(_context.get() or {}), **fields})
    try:
        yield
    finally:
        _context.reset(token)


def new_correlation_id() -> str:
    return uuid.uuid4().hex


class JsonFormatter(logging.Formatter):
    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets = tuple(s for s in secrets if s)

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "event": record.getMessage(),
            "logger": record.name,
        }
        payload.update(dict.fromkeys(FIXED_FIELDS))
        payload.update(_context.get() or {})
        payload.update({k: v for k, v in vars(record).items() if k not in _RECORD_ATTRS})
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return self._redact(json.dumps(payload, default=str))

    def _redact(self, text: str) -> str:
        # Safety net for secrets that leak via third-party messages or tracebacks.
        for secret in self._secrets:
            text = text.replace(secret, _REDACTED)
        return text


def configure_logging(level: int = logging.INFO, secrets: Iterable[str] = ()) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(secrets))
    logging.basicConfig(level=level, handlers=[handler], force=True)
    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(max(level, logging.WARNING))
