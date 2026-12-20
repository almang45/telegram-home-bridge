"""Handler contract: one implementation per feature, bound to the groups that name it."""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Protocol

from bridge.core.config import AppConfig, Group
from bridge.core.model import ModelClient
from bridge.core.telegram_api import FileSource
from bridge.core.updates import Incoming, Reply


@dataclass(frozen=True)
class ScheduledJob:
    name: str
    every: timedelta
    run: Callable[[], Awaitable[Sequence[Reply]]]


@dataclass(frozen=True)
class HandlerDeps:
    group: Group
    config: AppConfig
    model: ModelClient
    data_dir: Path
    files: FileSource


class Handler(Protocol):
    async def handle_message(self, message: Incoming) -> Sequence[Reply]: ...

    async def handle_callback(self, callback: Incoming) -> Sequence[Reply]: ...

    def scheduled_jobs(self) -> Sequence[ScheduledJob]: ...


HandlerFactory = Callable[[HandlerDeps], Handler]
