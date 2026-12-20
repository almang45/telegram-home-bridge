import json
from typing import Any

from telegram import Bot
from telegram.request import BaseRequest, RequestData

from bridge.core.telegram_api import PtbTelegram
from bridge.core.updates import Reply

TOKEN = "123456:fake-token-for-adapter-tests"


class RecordingRequest(BaseRequest):
    """Answers Bot API calls locally and records the method and parameters."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    @property
    def read_timeout(self) -> float | None:
        return 1

    async def initialize(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None

    async def do_request(
        self,
        url: str,
        method: str,
        request_data: RequestData | None = None,
        read_timeout: Any = None,
        write_timeout: Any = None,
        connect_timeout: Any = None,
        pool_timeout: Any = None,
    ) -> tuple[int, bytes]:
        name = url.rsplit("/", 1)[-1]
        params = request_data.parameters if request_data else {}
        self.calls.append((name, params))
        results: dict[str, Any] = {
            "getMe": {"id": 1, "is_bot": True, "first_name": "b", "username": "b"},
            "getUpdates": [],
            "sendMessage": {"message_id": 5, "date": 0, "chat": {"id": -1, "type": "group"}},
        }
        return 200, json.dumps({"ok": True, "result": results.get(name, True)}).encode()


async def test_adapter_calls_bot_api() -> None:
    request = RecordingRequest()
    bot = Bot(TOKEN, request=request, get_updates_request=request)
    tg = PtbTelegram(bot)
    async with bot:
        assert await tg.get_updates(offset=7, timeout=1) == ()
        await tg.send(-1, 3, Reply("hello", reply_to_message_id=9))
        await tg.send(-1, None, Reply("plain"))
        await tg.leave_chat(-1)
        await tg.answer_callback("cb")
    calls = dict(request.calls)
    assert calls["getUpdates"]["offset"] == 7
    assert calls["getUpdates"]["allowed_updates"] == ["message", "edited_message", "callback_query"]
    sends = [p for name, p in request.calls if name == "sendMessage"]
    assert sends[0]["message_thread_id"] == 3
    assert sends[0]["reply_parameters"]["message_id"] == 9
    assert "reply_parameters" not in sends[1]
    assert calls["leaveChat"]["chat_id"] == -1
    assert calls["answerCallbackQuery"]["callback_query_id"] == "cb"
