"""Telegram updates reduced to the fields handlers need, so handlers never depend on the SDK."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from telegram import Message, Update

ALLOWED_UPDATES = ("message", "edited_message", "callback_query")


@dataclass(frozen=True)
class Incoming:
    update_id: int
    kind: Literal["message", "edited_message", "callback_query"]
    chat_id: int
    chat_type: str
    thread_id: int | None
    user_id: int | None
    message_id: int | None
    text: str | None = None
    photo_file_id: str | None = None
    callback_id: str | None = None
    callback_data: str | None = None
    # Server time the message was sent; None for callbacks, whose message may be old.
    sent_at: datetime | None = None

    @property
    def queue_key(self) -> tuple[int, int | None]:
        return (self.chat_id, self.thread_id)


@dataclass(frozen=True)
class Reply:
    text: str
    reply_to_message_id: int | None = None


def from_update(update: Update) -> Incoming | None:
    """None for update kinds the bridge does not handle."""
    if update.callback_query is not None:
        cb = update.callback_query
        msg = cb.message
        if not isinstance(msg, Message):
            return None
        return Incoming(
            update_id=update.update_id,
            kind="callback_query",
            chat_id=msg.chat.id,
            chat_type=msg.chat.type,
            thread_id=_thread_id(msg.message_thread_id, msg.is_topic_message),
            user_id=cb.from_user.id,
            message_id=msg.message_id,
            callback_id=cb.id,
            callback_data=cb.data,
        )
    message = update.message or update.edited_message
    if message is None:
        return None
    return Incoming(
        update_id=update.update_id,
        kind="message" if update.message is not None else "edited_message",
        chat_id=message.chat.id,
        chat_type=message.chat.type,
        thread_id=_thread_id(message.message_thread_id, message.is_topic_message),
        user_id=message.from_user.id if message.from_user else None,
        message_id=message.message_id,
        text=message.text or message.caption,
        photo_file_id=message.photo[-1].file_id if message.photo else None,
        sent_at=message.date,
    )


def _thread_id(thread_id: int | None, is_topic: bool | None) -> int | None:
    # Replies in non-forum groups also carry message_thread_id; only forum topics route by it.
    return thread_id if is_topic else None
