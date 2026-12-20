"""The slice of the Telegram Bot API the bridge uses, behind a Protocol so tests can fake it."""

from collections.abc import Sequence
from typing import Protocol

from telegram import (
    Bot,
    BotCommand,
    BotCommandScopeChat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyParameters,
    Update,
)
from telegram.error import TelegramError

from bridge.core.updates import ALLOWED_UPDATES, Command, Reply


class DownloadError(Exception):
    """A file could not be fetched from Telegram."""


class FileTooLargeError(DownloadError):
    def __init__(self, size: int, limit: int) -> None:
        super().__init__(f"file has {size} bytes, limit {limit}")


class FileSource(Protocol):
    """The only Telegram access a handler gets: fetch a file into memory."""

    async def download(self, file_id: str, max_bytes: int) -> bytes: ...


class TelegramAPI(FileSource, Protocol):
    @property
    def bot_username(self) -> str | None:
        """The bot's @username; known once the bot is initialised."""
        ...

    async def get_updates(self, offset: int | None, timeout: int) -> Sequence[Update]: ...

    async def send(self, chat_id: int, thread_id: int | None, reply: Reply) -> int:
        """Send a message; returns its message_id."""
        ...

    async def edit(self, chat_id: int, message_id: int, text: str) -> None: ...

    async def leave_chat(self, chat_id: int) -> None: ...

    async def answer_callback(self, callback_id: str, text: str | None = None) -> None: ...

    async def set_commands(self, chat_id: int, commands: Sequence[Command]) -> None: ...


class PtbTelegram:
    def __init__(self, bot: Bot) -> None:
        self.bot = bot

    @property
    def bot_username(self) -> str | None:
        return self.bot.username

    async def get_updates(self, offset: int | None, timeout: int) -> Sequence[Update]:
        return await self.bot.get_updates(
            offset=offset, timeout=timeout, allowed_updates=list(ALLOWED_UPDATES)
        )

    async def send(self, chat_id: int, thread_id: int | None, reply: Reply) -> int:
        reply_to = (
            ReplyParameters(reply.reply_to_message_id, allow_sending_without_reply=True)
            if reply.reply_to_message_id is not None
            else None
        )
        markup = (
            InlineKeyboardMarkup(
                [[InlineKeyboardButton(b.label, callback_data=b.data) for b in reply.buttons]]
            )
            if reply.buttons
            else None
        )
        sent = await self.bot.send_message(
            chat_id=chat_id,
            text=reply.text,
            message_thread_id=thread_id,
            reply_parameters=reply_to,
            reply_markup=markup,
        )
        return sent.message_id

    async def edit(self, chat_id: int, message_id: int, text: str) -> None:
        # No reply_markup: Telegram removes the inline keyboard with the edit.
        await self.bot.edit_message_text(text=text, chat_id=chat_id, message_id=message_id)

    async def leave_chat(self, chat_id: int) -> None:
        await self.bot.leave_chat(chat_id)

    async def answer_callback(self, callback_id: str, text: str | None = None) -> None:
        await self.bot.answer_callback_query(callback_id, text=text)

    async def set_commands(self, chat_id: int, commands: Sequence[Command]) -> None:
        await self.bot.set_my_commands(
            [BotCommand(c.name, c.description) for c in commands],
            scope=BotCommandScopeChat(chat_id),
        )

    async def download(self, file_id: str, max_bytes: int) -> bytes:
        try:
            file = await self.bot.get_file(file_id)
            # Checked before downloading, so an oversized file is never pulled into memory.
            if file.file_size is not None and file.file_size > max_bytes:
                raise FileTooLargeError(file.file_size, max_bytes)
            data = await file.download_as_bytearray()
        except TelegramError as exc:
            raise DownloadError(type(exc).__name__) from exc
        if len(data) > max_bytes:
            raise FileTooLargeError(len(data), max_bytes)
        return bytes(data)
