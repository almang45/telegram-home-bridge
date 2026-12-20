"""Telegram updates reduced to the fields handlers need, so handlers never depend on the SDK."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from telegram import Message, Update
from telegram import PhotoSize as TgPhotoSize

# No edited_message: handlers have no edit semantics yet (M2), and acting on an edit as a new
# message would double-log a meal. Re-add with an explicit edit path.
ALLOWED_UPDATES = ("message", "callback_query")


@dataclass(frozen=True)
class PhotoSize:
    file_id: str
    width: int
    height: int
    file_size: int | None


@dataclass(frozen=True)
class Document:
    file_id: str
    mime_type: str | None
    file_size: int | None


@dataclass(frozen=True)
class Incoming:
    update_id: int
    kind: Literal["message", "callback_query"]
    chat_id: int
    chat_type: str
    thread_id: int | None
    user_id: int | None
    message_id: int | None
    text: str | None = None
    # One entry per photo (several for a merged album), each with its sizes smallest first.
    photos: tuple[tuple[PhotoSize, ...], ...] = ()
    # Files sent as documents (several for a merged album).
    documents: tuple[Document, ...] = ()
    media_group_id: str | None = None
    user_name: str | None = None
    callback_id: str | None = None
    callback_data: str | None = None
    # Server time the message was sent; None for callbacks, whose message may be old.
    sent_at: datetime | None = None
    reply_to_message_id: int | None = None

    @property
    def queue_key(self) -> tuple[int, int | None]:
        return (self.chat_id, self.thread_id)


@dataclass(frozen=True)
class Button:
    label: str
    data: str  # callback_data; the Bot API allows at most 64 bytes


@dataclass(frozen=True)
class Command:
    """A bot command shown in Telegram's menu for a group's chat."""

    name: str  # without the slash; Bot API: 1-32 of a-z, 0-9 and _
    description: str


@dataclass(frozen=True)
class Reply:
    """A new message; replies are plain text, so nothing in `text` is parsed as markup."""

    text: str
    reply_to_message_id: int | None = None
    buttons: tuple[Button, ...] = ()
    # Gets the sent message's id (to edit it later); not called when sending failed.
    on_sent: Callable[[int], None] | None = field(default=None, compare=False)


@dataclass(frozen=True)
class Edit:
    """Replace a bot message's text and drop its buttons, so they cannot be pressed again."""

    message_id: int
    text: str


@dataclass(frozen=True)
class Notice:
    """Short popup answering the button press being handled, instead of a chat message."""

    text: str


Outgoing = Reply | Edit | Notice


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
    message = update.message
    if message is None:
        return None
    return Incoming(
        update_id=update.update_id,
        kind="message",
        chat_id=message.chat.id,
        chat_type=message.chat.type,
        thread_id=_thread_id(message.message_thread_id, message.is_topic_message),
        user_id=message.from_user.id if message.from_user else None,
        message_id=message.message_id,
        text=message.text or message.caption,
        photos=(_sizes(message.photo),) if message.photo else (),
        documents=_documents(message),
        media_group_id=message.media_group_id,
        user_name=message.from_user.first_name if message.from_user else None,
        sent_at=message.date,
        reply_to_message_id=_reply_to(message),
    )


def _sizes(photo: Sequence[TgPhotoSize]) -> tuple[PhotoSize, ...]:
    return tuple(PhotoSize(p.file_id, p.width, p.height, p.file_size) for p in photo)


def _documents(message: Message) -> tuple[Document, ...]:
    doc = message.document
    return () if doc is None else (Document(doc.file_id, doc.mime_type, doc.file_size),)


def _reply_to(message: Message) -> int | None:
    target = message.reply_to_message
    if target is None:
        return None
    # In a forum topic every message "replies" to the topic's first message; that is no reply.
    if message.is_topic_message and target.message_id == message.message_thread_id:
        return None
    return target.message_id


def _thread_id(thread_id: int | None, is_topic: bool | None) -> int | None:
    # Replies in non-forum groups also carry message_thread_id; only forum topics route by it.
    return thread_id if is_topic else None
