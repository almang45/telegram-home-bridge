"""The slice of the Telegram Bot API the bridge uses, behind a Protocol so tests can fake it."""

from collections.abc import Sequence
from typing import Protocol

from telegram import Bot, ReplyParameters, Update

from bridge.core.updates import ALLOWED_UPDATES, Reply


class TelegramAPI(Protocol):
    async def get_updates(self, offset: int | None, timeout: int) -> Sequence[Update]: ...

    async def send(self, chat_id: int, thread_id: int | None, reply: Reply) -> None: ...

    async def leave_chat(self, chat_id: int) -> None: ...

    async def answer_callback(self, callback_id: str) -> None: ...


class PtbTelegram:
    def __init__(self, bot: Bot) -> None:
        self.bot = bot

    async def get_updates(self, offset: int | None, timeout: int) -> Sequence[Update]:
        return await self.bot.get_updates(
            offset=offset, timeout=timeout, allowed_updates=list(ALLOWED_UPDATES)
        )

    async def send(self, chat_id: int, thread_id: int | None, reply: Reply) -> None:
        reply_to = (
            ReplyParameters(reply.reply_to_message_id, allow_sending_without_reply=True)
            if reply.reply_to_message_id is not None
            else None
        )
        await self.bot.send_message(
            chat_id=chat_id, text=reply.text, message_thread_id=thread_id, reply_parameters=reply_to
        )

    async def leave_chat(self, chat_id: int) -> None:
        await self.bot.leave_chat(chat_id)

    async def answer_callback(self, callback_id: str) -> None:
        await self.bot.answer_callback_query(callback_id)
