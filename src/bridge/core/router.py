"""Maps (chat_id, thread_id) to exactly one configured group and its handler instance."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from bridge.core.config import AppConfig, Group
from bridge.core.limits import LimitedModelClient
from bridge.core.model import ModelClient
from bridge.core.telegram_api import FileSource
from bridge.handlers.base import Handler, HandlerDeps, HandlerFactory
from bridge.storage.core_repo import CoreRepository

RouteKey = tuple[int, int | None]


@dataclass(frozen=True)
class Route:
    group: Group
    handler: Handler


class Router:
    def __init__(self, routes: Mapping[RouteKey, Route]) -> None:
        self._routes = dict(routes)

    @classmethod
    def build(  # noqa: PLR0913 - wiring point: one argument per dependency handlers receive
        cls,
        config: AppConfig,
        registry: Mapping[str, HandlerFactory],
        model: ModelClient,
        repo: CoreRepository,
        data_dir: Path,
        *,
        files: FileSource,
        bot_username: str | None = None,
    ) -> "Router":
        routes: dict[RouteKey, Route] = {}
        for group in config.groups:
            limited = LimitedModelClient(model, group, config.limits.daily_model_calls, repo)
            handler = registry[group.handler](
                HandlerDeps(group, config, limited, data_dir, files, bot_username)
            )
            routes[(group.chat_id, group.thread_id)] = Route(group, handler)
        return cls(routes)

    def routes(self) -> tuple[Route, ...]:
        return tuple(self._routes.values())

    def resolve(self, chat_id: int, thread_id: int | None) -> Route | None:
        # A topic-specific route wins; otherwise the whole chat's route applies to every topic.
        return self._routes.get((chat_id, thread_id)) or self._routes.get((chat_id, None))

    def knows_chat(self, chat_id: int) -> bool:
        return any(key[0] == chat_id for key in self._routes)
