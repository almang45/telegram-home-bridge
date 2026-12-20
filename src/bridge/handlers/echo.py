"""Dummy handler for end-to-end tests: echoes text back, makes no model call."""

from collections.abc import Sequence

from bridge.core.updates import Command, Incoming, Outgoing, Reply
from bridge.handlers.base import HandlerDeps, ScheduledJob


class EchoHandler:
    def __init__(self, deps: HandlerDeps) -> None:
        self._deps = deps

    async def handle_message(self, message: Incoming) -> Sequence[Outgoing]:
        if message.photos:
            return [Reply("photo received", message.message_id)]
        if not message.text:
            return []
        return [Reply(message.text, message.message_id)]

    async def handle_callback(self, callback: Incoming) -> Sequence[Outgoing]:
        return [Reply(f"callback: {callback.callback_data}")]

    def scheduled_jobs(self) -> Sequence[ScheduledJob]:
        return ()

    def commands(self) -> Sequence[Command]:
        return ()
