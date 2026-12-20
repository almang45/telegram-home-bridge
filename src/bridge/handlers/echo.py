"""Dummy handler for end-to-end tests: echoes text back, makes no model call."""

from collections.abc import Sequence

from bridge.core.updates import Incoming, Reply
from bridge.handlers.base import HandlerDeps, ScheduledJob


class EchoHandler:
    def __init__(self, deps: HandlerDeps) -> None:
        self._deps = deps

    async def handle_message(self, message: Incoming) -> Sequence[Reply]:
        if message.photo_file_id is not None:
            return [Reply("photo received", message.message_id)]
        if not message.text:
            return []
        return [Reply(message.text, message.message_id)]

    async def handle_callback(self, callback: Incoming) -> Sequence[Reply]:
        return [Reply(f"callback: {callback.callback_data}")]

    def scheduled_jobs(self) -> Sequence[ScheduledJob]:
        return ()
