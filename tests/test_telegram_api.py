import json
from typing import Any

import pytest
from telegram import Bot
from telegram.request import BaseRequest, RequestData

from bridge.core.telegram_api import DownloadError, FileTooLargeError, PtbTelegram
from bridge.core.updates import Button, Command, Reply

TOKEN = "123456:fake-token-for-adapter-tests"


class RecordingRequest(BaseRequest):
    """Answers Bot API calls locally and records the method and parameters."""

    def __init__(self, file_size: int = 3, file_body: bytes = b"img") -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.file_size = file_size
        self.file_body = file_body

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
        if "/file/bot" in url:
            self.calls.append(("download", {}))
            return 200, self.file_body
        params = request_data.parameters if request_data else {}
        self.calls.append((name, params))
        results: dict[str, Any] = {
            "getMe": {"id": 1, "is_bot": True, "first_name": "b", "username": "b"},
            "getUpdates": [],
            "sendMessage": {"message_id": 5, "date": 0, "chat": {"id": -1, "type": "group"}},
            "editMessageText": {"message_id": 5, "date": 0, "chat": {"id": -1, "type": "group"}},
            "getFile": {
                "file_id": "f",
                "file_unique_id": "u",
                "file_size": self.file_size,
                "file_path": "photos/f.jpg",
            },
        }
        return 200, json.dumps({"ok": True, "result": results.get(name, True)}).encode()


async def test_adapter_calls_bot_api() -> None:
    request = RecordingRequest()
    bot = Bot(TOKEN, request=request, get_updates_request=request)
    tg = PtbTelegram(bot)
    async with bot:
        assert tg.bot_username == "b"  # from getMe during initialize
        assert await tg.get_updates(offset=7, timeout=1) == ()
        await tg.send(-1, 3, Reply("hello", reply_to_message_id=9))
        await tg.send(-1, None, Reply("plain"))
        await tg.leave_chat(-1)
        await tg.answer_callback("cb")
        assert await tg.send(-1, None, Reply("pick", buttons=(Button("Simpan", "cal:s:1"),))) == 5
        await tg.edit(-1, 5, "done")
        await tg.answer_callback("cb2", "Tersimpan.")
    calls = dict(request.calls)
    assert calls["getUpdates"]["offset"] == 7
    assert calls["getUpdates"]["allowed_updates"] == ["message", "callback_query"]
    sends = [p for name, p in request.calls if name == "sendMessage"]
    assert sends[0]["message_thread_id"] == 3
    assert sends[0]["reply_parameters"]["message_id"] == 9
    assert "reply_parameters" not in sends[1]
    assert calls["leaveChat"]["chat_id"] == -1
    answers = [p for name, p in request.calls if name == "answerCallbackQuery"]
    assert answers[0]["callback_query_id"] == "cb"
    assert "text" not in answers[0]
    assert answers[1]["text"] == "Tersimpan."
    assert "reply_markup" not in sends[0]
    keyboard = sends[2]["reply_markup"]["inline_keyboard"]
    assert keyboard == [[{"text": "Simpan", "callback_data": "cal:s:1"}]]
    # Editing without reply_markup is what removes the buttons.
    assert calls["editMessageText"] == {"chat_id": -1, "message_id": 5, "text": "done"}


async def test_commands_are_scoped_to_the_chat() -> None:
    request = RecordingRequest()
    bot = Bot(TOKEN, request=request, get_updates_request=request)
    async with bot:
        await PtbTelegram(bot).set_commands(-7, (Command("today", "Ringkasan hari ini"),))
    [params] = [p for name, p in request.calls if name == "setMyCommands"]
    assert params["scope"] == {"type": "chat", "chat_id": -7}
    assert [c["command"] for c in params["commands"]] == ["today"]


async def test_download_reads_into_memory() -> None:
    request = RecordingRequest()
    bot = Bot(TOKEN, request=request, get_updates_request=request)
    async with bot:
        assert await PtbTelegram(bot).download("f", max_bytes=10) == b"img"


async def test_download_refuses_oversized_file_before_fetching() -> None:
    request = RecordingRequest(file_size=11)
    bot = Bot(TOKEN, request=request, get_updates_request=request)
    async with bot:
        with pytest.raises(FileTooLargeError):
            await PtbTelegram(bot).download("f", max_bytes=10)
    assert "download" not in dict(request.calls)


async def test_download_checks_actual_size() -> None:
    # getFile may omit or understate file_size; the body is checked as well.
    request = RecordingRequest(file_size=1, file_body=b"x" * 11)
    bot = Bot(TOKEN, request=request, get_updates_request=request)
    async with bot:
        with pytest.raises(FileTooLargeError):
            await PtbTelegram(bot).download("f", max_bytes=10)


async def test_download_wraps_telegram_errors() -> None:
    class Failing(RecordingRequest):
        async def do_request(self, url: str, method: str, *args: Any, **kw: Any) -> Any:
            if url.endswith("getFile"):
                return 400, b'{"ok": false, "error_code": 400, "description": "file is too big"}'
            return await super().do_request(url, method, *args, **kw)

    request = Failing()
    bot = Bot(TOKEN, request=request, get_updates_request=request)
    async with bot:
        with pytest.raises(DownloadError):
            await PtbTelegram(bot).download("f", max_bytes=10)
