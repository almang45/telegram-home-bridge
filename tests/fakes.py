"""In-memory stand-ins for Telegram and the model, so tests never touch the network."""

import asyncio
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ValidationError
from telegram import Update

from bridge.core.config import AppConfig, load_config
from bridge.core.model import Image, ModelError, SchemaMismatchError
from bridge.core.telegram_api import DownloadError, FileTooLargeError
from bridge.core.updates import Command, Incoming, Outgoing, Reply
from bridge.handlers.base import HandlerDeps, ScheduledJob
from bridge.handlers.calorie.handler import CalorieHandler
from bridge.handlers.echo import EchoHandler

GROUP_A = -1001
GROUP_B = -1002
ALICE = 11
BOB = 22


def make_update(
    update_id: int,
    *,
    chat_id: int = GROUP_A,
    user_id: int = ALICE,
    text: str | None = "hi",
    chat_type: str = "supergroup",
    thread_id: int | None = None,
    photo: bool = False,
    caption: str | None = None,
    media_group_id: str | None = None,
    document: dict[str, Any] | None = None,
    edited: bool = False,
    new_member: int | None = None,
    date: int | None = None,
    service: dict[str, Any] | None = None,
    reply_to: int | None = None,
) -> Update:
    message: dict[str, Any] = {
        "message_id": update_id * 10,
        # Live by default; pass an old date to simulate backlog from downtime.
        "date": int(time.time()) + 1 if date is None else date,
        "chat": {"id": chat_id, "type": chat_type},
        "from": {"id": user_id, "is_bot": False, "first_name": "u"},
    }
    if text is not None:
        message["text"] = text
    if thread_id is not None:
        message.update(message_thread_id=thread_id, is_topic_message=True)
    if photo:
        message["photo"] = [
            {"file_id": f"small{update_id}", "file_unique_id": "s", "width": 90, "height": 60},
            {"file_id": f"mid{update_id}", "file_unique_id": "m", "width": 800, "height": 600},
            {
                "file_id": f"big{update_id}",
                "file_unique_id": "b",
                "width": 2560,
                "height": 1920,
                "file_size": 900_000,
            },
        ]
    if caption is not None:
        message["caption"] = caption
    if media_group_id is not None:
        message["media_group_id"] = media_group_id
    if document is not None:
        message["document"] = {"file_unique_id": "d", **document}
    if new_member is not None:
        message["new_chat_members"] = [{"id": new_member, "is_bot": True, "first_name": "bot"}]
    if reply_to is not None:
        message["reply_to_message"] = {
            "message_id": reply_to,
            "date": message["date"],
            "chat": message["chat"],
        }
    message.update(service or {})
    key = "edited_message" if edited else "message"
    return Update.de_json({"update_id": update_id, key: message}, None)


def callback_update(
    update_id: int,
    *,
    chat_id: int = GROUP_A,
    user_id: int = ALICE,
    data: str = "yes",
    message_id: int = 1,
) -> Update:
    message = {
        "message_id": message_id,
        "date": 1_700_000_000,
        "chat": {"id": chat_id, "type": "supergroup"},
    }
    return Update.de_json(
        {
            "update_id": update_id,
            "callback_query": {
                "id": f"cb{update_id}",
                "from": {"id": user_id, "is_bot": False, "first_name": "u"},
                "chat_instance": "ci",
                "data": data,
                "message": message,
            },
        },
        None,
    )


class FakeTelegram:
    """Behaves like the Bot API's update queue: updates stay until an offset confirms them."""

    def __init__(self, server: Sequence[Update] = ()) -> None:
        self.server = list(server)
        self.offsets: list[int | None] = []
        self.errors: list[BaseException] = []
        self.sent: list[tuple[int, int | None, str]] = []
        self.left: list[int] = []
        self.answered: list[str] = []
        self.notices: list[str | None] = []
        self.replies: list[Reply] = []
        self.edits: list[tuple[int, int, str]] = []
        self.files: dict[str, bytes] = {}
        self.downloads: list[str] = []
        self.block = False
        self.bot_username: str | None = "family_bot"
        self.commands: dict[int, tuple[str, ...]] = {}
        self.command_errors: list[BaseException] = []
        self.send_errors: list[BaseException] = []

    async def get_updates(self, offset: int | None, timeout: int) -> Sequence[Update]:
        self.offsets.append(offset)
        if self.errors:
            raise self.errors.pop(0)
        if offset is not None:
            self.server = [u for u in self.server if u.update_id >= offset]
        if self.block:
            await asyncio.Event().wait()
        if not self.server:
            await asyncio.sleep(0.005)
        return tuple(self.server)

    async def send(self, chat_id: int, thread_id: int | None, reply: Reply) -> int:
        if self.send_errors:
            raise self.send_errors.pop(0)
        self.sent.append((chat_id, thread_id, reply.text))
        self.replies.append(reply)
        return 1000 + len(self.sent)

    async def edit(self, chat_id: int, message_id: int, text: str) -> None:
        self.edits.append((chat_id, message_id, text))

    async def leave_chat(self, chat_id: int) -> None:
        self.left.append(chat_id)

    async def answer_callback(self, callback_id: str, text: str | None = None) -> None:
        self.answered.append(callback_id)
        self.notices.append(text)

    async def set_commands(self, chat_id: int, commands: Sequence[Command]) -> None:
        if self.command_errors:
            raise self.command_errors.pop(0)
        self.commands[chat_id] = tuple(c.name for c in commands)

    async def download(self, file_id: str, max_bytes: int) -> bytes:
        self.downloads.append(file_id)
        data = self.files.get(file_id)
        if data is None:
            raise DownloadError("BadRequest")
        if len(data) > max_bytes:
            raise FileTooLargeError(len(data), max_bytes)
        return data

    def texts(self, chat_id: int | None = None) -> list[str]:
        return [t for c, _, t in self.sent if chat_id is None or c == chat_id]


class Answer(BaseModel):
    text: str


class FakeModelClient:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def complete[T: BaseModel](
        self,
        schema: type[T],
        *,
        model: str,
        system: str,
        prompt: str,
        images: Sequence[Image] = (),
    ) -> T:
        self.calls.append(prompt)
        return schema.model_validate({"text": f"model:{prompt}"})


@dataclass(frozen=True)
class ModelCall:
    schema: type[BaseModel]
    model: str
    system: str
    prompt: str
    images: tuple[Image, ...]


class ScriptedModel:
    """Answers each call with the next scripted payload, validated like the real client."""

    def __init__(self, *responses: dict[str, Any] | ModelError) -> None:
        self.responses = list(responses)
        self.calls: list[ModelCall] = []

    async def complete[T: BaseModel](
        self,
        schema: type[T],
        *,
        model: str,
        system: str,
        prompt: str,
        images: Sequence[Image] = (),
    ) -> T:
        self.calls.append(ModelCall(schema, model, system, prompt, tuple(images)))
        response = self.responses.pop(0)
        if isinstance(response, ModelError):
            raise response
        try:
            return schema.model_validate(response)
        except ValidationError:
            raise SchemaMismatchError(schema.__name__) from None


class ModelHandler(EchoHandler):
    async def handle_message(self, message: Incoming) -> Sequence[Outgoing]:
        answer = await self._deps.model.complete(
            Answer, model="m", system="s", prompt=message.text or ""
        )
        return [Reply(answer.text)]


class CarefulHandler(ModelHandler):
    """Falls back on any model failure, like a real handler degrading gracefully."""

    async def handle_message(self, message: Incoming) -> Sequence[Outgoing]:
        try:
            return await super().handle_message(message)
        except ModelError:
            return [Reply("fallback")]


class PhotoCountHandler(EchoHandler):
    async def handle_message(self, message: Incoming) -> Sequence[Outgoing]:
        docs = f" documents={len(message.documents)}" if message.documents else ""
        return [Reply(f"photos={len(message.photos)} text={message.text}{docs}")]


class OutgoingHandler(EchoHandler):
    """Returns whatever the test puts in `out`; runs `job` on a schedule when set."""

    def __init__(self, deps: HandlerDeps) -> None:
        super().__init__(deps)
        self.out: list[Outgoing] = []
        self.job: ScheduledJob | None = None

    async def handle_message(self, message: Incoming) -> Sequence[Outgoing]:
        return self.out

    async def handle_callback(self, callback: Incoming) -> Sequence[Outgoing]:
        return self.out

    def scheduled_jobs(self) -> Sequence[ScheduledJob]:
        return () if self.job is None else (self.job,)


class BoomHandler(EchoHandler):
    async def handle_message(self, message: Incoming) -> Sequence[Outgoing]:
        raise RuntimeError("handler bug")


class GateHandler(EchoHandler):
    """Blocks each message until released, recording the order handling started."""

    def __init__(self, deps: HandlerDeps) -> None:
        super().__init__(deps)
        self.started: list[str | None] = []
        self.release = asyncio.Event()
        self.delays: dict[str, float] = {}

    async def handle_message(self, message: Incoming) -> Sequence[Outgoing]:
        self.started.append(message.text)
        delay = self.delays.get(message.text or "")
        if delay is not None:
            await asyncio.sleep(delay)
        else:
            await self.release.wait()
        return await super().handle_message(message)

    def scheduled_jobs(self) -> Sequence[ScheduledJob]:
        return ()


class MenuHandler(EchoHandler):
    def commands(self) -> Sequence[Command]:
        return (Command("today", "x"), Command("week", "y"))


REGISTRY = {
    "menu": MenuHandler,
    "echo": EchoHandler,
    "model": ModelHandler,
    "careful": CarefulHandler,
    "boom": BoomHandler,
    "count": PhotoCountHandler,
    "calorie": CalorieHandler,
    "out": OutgoingHandler,
    "gate": GateHandler,
}


def make_config(tmp_path: Path, groups: list[dict[str, Any]], **top: Any) -> AppConfig:
    path = tmp_path / "groups.yaml"
    path.write_text(yaml.safe_dump({"groups": groups, **top}), encoding="utf-8")
    return load_config(path, data_dir=tmp_path, handlers=REGISTRY.keys())


def group(name: str, chat_id: int, handler: str = "echo", **extra: Any) -> dict[str, Any]:
    return {"name": name, "chat_id": chat_id, "handler": handler, "allowed_users": [ALICE], **extra}
