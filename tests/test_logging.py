import json
import logging
import sys

from bridge.core.logging import JsonFormatter


def _record() -> logging.LogRecord:
    return logging.LogRecord("t", logging.INFO, __file__, 1, "hi %s", ("there",), None)


def test_formats_json() -> None:
    out = json.loads(JsonFormatter().format(_record()))
    assert out["msg"] == "hi there"
    assert out["level"] == "INFO"
    assert "exc" not in out


def test_includes_exception() -> None:
    record = _record()
    try:
        raise ValueError("boom")
    except ValueError:
        record.exc_info = sys.exc_info()
    out = json.loads(JsonFormatter().format(record))
    assert "ValueError: boom" in out["exc"]
