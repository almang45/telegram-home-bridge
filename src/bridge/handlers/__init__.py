"""Handler registry: the names groups.yaml may use for `handler`."""

from bridge.handlers.base import HandlerFactory
from bridge.handlers.echo import EchoHandler

REGISTRY: dict[str, HandlerFactory] = {"echo": EchoHandler}
