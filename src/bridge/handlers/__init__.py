"""Handler registry: the names groups.yaml may use for `handler`."""

from bridge.handlers.base import HandlerFactory
from bridge.handlers.calorie.handler import CalorieHandler
from bridge.handlers.echo import EchoHandler

REGISTRY: dict[str, HandlerFactory] = {"calorie": CalorieHandler, "echo": EchoHandler}
