from telegram import Update

from bridge.core.updates import Document, from_update
from tests.fakes import ALICE, GROUP_A, callback_update, make_update


def test_message() -> None:
    inc = from_update(make_update(3, text="hi"))
    assert inc is not None
    assert (inc.kind, inc.chat_id, inc.user_id, inc.text, inc.thread_id) == (
        "message",
        GROUP_A,
        ALICE,
        "hi",
        None,
    )
    assert inc.queue_key == (GROUP_A, None)


def test_photo_keeps_every_size_caption_and_album() -> None:
    inc = from_update(make_update(3, photo=True, text=None, caption="1 piring", media_group_id="g"))
    assert inc is not None
    [sizes] = inc.photos
    assert [s.file_id for s in sizes] == ["small3", "mid3", "big3"]
    assert (sizes[-1].width, sizes[-1].height, sizes[-1].file_size) == (2560, 1920, 900_000)
    assert (inc.text, inc.media_group_id, inc.user_name, inc.documents) == (
        "1 piring",
        "g",
        "u",
        (),
    )


def test_document_is_kept() -> None:
    doc = {"file_id": "d1", "mime_type": "application/pdf", "file_size": 10}
    inc = from_update(make_update(3, text=None, document=doc))
    assert inc is not None
    assert inc.documents == (Document("d1", "application/pdf", 10),)
    assert inc.photos == ()


def test_edited_message_is_not_handled() -> None:
    assert from_update(make_update(3, edited=True)) is None


def test_forum_topic_sets_thread() -> None:
    inc = from_update(make_update(3, thread_id=9))
    assert inc is not None
    assert inc.thread_id == 9


def test_reply_thread_in_plain_group_is_ignored() -> None:
    update = Update.de_json(
        {
            "update_id": 1,
            "message": {
                "message_id": 5,
                "date": 1,
                "chat": {"id": GROUP_A, "type": "supergroup"},
                "from": {"id": ALICE, "is_bot": False, "first_name": "u"},
                "message_thread_id": 4,
                "text": "reply",
            },
        },
        None,
    )
    inc = from_update(update)
    assert inc is not None
    assert inc.thread_id is None


def test_reply_keeps_the_replied_message_id() -> None:
    inc = from_update(make_update(3, reply_to=7))
    assert inc is not None
    assert inc.reply_to_message_id == 7
    plain = from_update(make_update(4))
    assert plain is not None
    assert plain.reply_to_message_id is None


def test_topic_root_is_not_a_reply() -> None:
    inc = from_update(make_update(3, thread_id=9, reply_to=9))
    assert inc is not None
    assert inc.reply_to_message_id is None
    real = from_update(make_update(4, thread_id=9, reply_to=12))
    assert real is not None
    assert real.reply_to_message_id == 12


def test_callback() -> None:
    inc = from_update(callback_update(4))
    assert inc is not None
    assert (inc.kind, inc.callback_id, inc.callback_data, inc.user_id) == (
        "callback_query",
        "cb4",
        "yes",
        ALICE,
    )
