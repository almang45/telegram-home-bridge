from telegram import Update

from bridge.core.updates import from_update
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


def test_photo_uses_largest_size_and_caption() -> None:
    inc = from_update(make_update(3, photo=True, text=None))
    assert inc is not None
    assert inc.photo_file_id == "big3"


def test_edited_message() -> None:
    inc = from_update(make_update(3, edited=True))
    assert inc is not None
    assert inc.kind == "edited_message"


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


def test_callback() -> None:
    inc = from_update(callback_update(4))
    assert inc is not None
    assert (inc.kind, inc.callback_id, inc.callback_data, inc.user_id) == (
        "callback_query",
        "cb4",
        "yes",
        ALICE,
    )
