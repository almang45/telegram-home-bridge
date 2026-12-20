import asyncio
import io
import json
import logging
import sys
from collections.abc import Iterator

import pytest

from bridge.core.logging import (
    FIXED_FIELDS,
    JsonFormatter,
    configure_logging,
    log_context,
    new_correlation_id,
)


def _record(msg: str = "hi %s", args: tuple[object, ...] = ("there",)) -> logging.LogRecord:
    return logging.LogRecord("t", logging.INFO, __file__, 1, msg, args, None)


@pytest.fixture
def captured() -> Iterator[io.StringIO]:
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(JsonFormatter(secrets=["s3cr3t-value"]))
    logger = logging.getLogger("captured")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    yield buf
    logger.removeHandler(handler)


def _lines(buf: io.StringIO) -> list[dict[str, object]]:
    return [json.loads(line) for line in buf.getvalue().splitlines()]


def test_formats_json_with_fixed_fields() -> None:
    out = json.loads(JsonFormatter().format(_record()))
    assert out["event"] == "hi there"
    assert out["level"] == "INFO"
    assert {"ts", "level", "event", *FIXED_FIELDS} <= out.keys()
    assert out["chat_id"] is None
    assert "exc" not in out


def test_includes_exception() -> None:
    record = _record()
    try:
        raise ValueError("boom")
    except ValueError:
        record.exc_info = sys.exc_info()
    out = json.loads(JsonFormatter().format(record))
    assert "ValueError: boom" in out["exc"]


def test_extra_fields_are_emitted(captured: io.StringIO) -> None:
    logging.getLogger("captured").info("model.call", extra={"input_tokens": 3})
    assert _lines(captured)[0]["input_tokens"] == 3


async def test_one_update_logs_share_correlation_id(captured: io.StringIO) -> None:
    log = logging.getLogger("captured")

    async def process(update_id: int) -> None:
        with log_context(correlation_id=new_correlation_id(), update_id=update_id):
            log.info("update.received")
            await asyncio.sleep(0)
            with log_context(handler="echo"):
                log.info("handler.done")

    await asyncio.gather(process(1), process(2))
    log.info("outside")
    lines = _lines(captured)
    by_update: dict[object, set[object]] = {}
    for line in lines[:-1]:
        by_update.setdefault(line["update_id"], set()).add(line["correlation_id"])
    assert all(len(ids) == 1 for ids in by_update.values())
    assert by_update[1] != by_update[2]
    assert lines[-1]["correlation_id"] is None


def test_secrets_are_redacted(captured: io.StringIO) -> None:
    logging.getLogger("captured").warning("url https://x/bots3cr3t-value/getUpdates")
    assert "s3cr3t-value" not in captured.getvalue()
    assert "[REDACTED]" in captured.getvalue()


def test_configure_logging_quiets_http_clients() -> None:
    configure_logging()
    assert logging.getLogger("httpx").getEffectiveLevel() == logging.WARNING
    assert logging.getLogger("bridge").getEffectiveLevel() == logging.INFO
