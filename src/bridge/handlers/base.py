"""Handler contract: one implementation per feature, bound to the groups that name it."""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Protocol

from bridge.core.config import AppConfig, Group
from bridge.core.model import ModelClient
from bridge.core.telegram_api import FileSource
from bridge.core.updates import Command, Incoming, Outgoing


@dataclass(frozen=True)
class ScheduledJob:
    name: str
    every: timedelta
    # Output goes to the group's chat (and topic); Notice has no button press to answer here.
    run: Callable[[], Awaitable[Sequence[Outgoing]]]


@dataclass(frozen=True)
class HandlerDeps:
    group: Group
    config: AppConfig
    model: ModelClient
    data_dir: Path
    files: FileSource
    # Our own @username, to tell "/cmd@us" from a command addressed to another bot.
    bot_username: str | None = None


class Handler(Protocol):
    async def handle_message(self, message: Incoming) -> Sequence[Outgoing]: ...

    async def handle_callback(self, callback: Incoming) -> Sequence[Outgoing]: ...

    def scheduled_jobs(self) -> Sequence[ScheduledJob]: ...

    def commands(self) -> Sequence[Command]: ...


HandlerFactory = Callable[[HandlerDeps], Handler]
