import json
import logging
from collections.abc import Callable
from typing import Any

import anthropic
import httpx2
import pytest
from pydantic import BaseModel, SecretStr

from bridge.core.model import (
    DEFAULT_MAX_TOKENS,
    MAX_RETRIES,
    REQUEST_TIMEOUT,
    SDK_INITIAL_RETRY_DELAY_S,
    SDK_MAX_RETRY_DELAY_S,
    WORST_CASE_S,
    AnthropicModelClient,
    Image,
    MaxTokensError,
    ModelAPIError,
    RefusalError,
    SchemaMismatchError,
    UnexpectedStopError,
    build_anthropic,
)
from tests.conftest import NetworkBlockedError


class Meal(BaseModel):
    name: str
    kcal: int


Handler = Callable[[httpx2.Request], httpx2.Response]


def _message(text: str, stop_reason: str = "end_turn", **extra: Any) -> dict[str, Any]:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-5-5",
        "content": [
            {"type": "thinking", "thinking": "", "signature": "s"},
            {"type": "text", "text": text},
        ],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 7},
        **extra,
    }


def _client(handler: Handler, max_retries: int = 0) -> AnthropicModelClient:
    http = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    sdk = anthropic.AsyncAnthropic(api_key="sk-ant-fake", http_client=http, max_retries=max_retries)
    return AnthropicModelClient(sdk)


def _reply(body: dict[str, Any], requests: list[dict[str, Any]] | None = None) -> Handler:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if requests is not None:
            requests.append(json.loads(request.content))
        return httpx2.Response(200, json=body)

    return handler


async def _complete(client: AnthropicModelClient) -> Meal:
    return await client.complete(Meal, model="claude-sonnet-5-5", system="sys", prompt="p")


async def test_returns_validated_object_and_builds_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sent: list[dict[str, Any]] = []
    client = _client(_reply(_message('{"name": "rice", "kcal": 200}'), sent))
    caplog.set_level(logging.INFO)
    meal = await client.complete(
        Meal,
        model="claude-sonnet-5-5",
        system="system prompt",
        prompt="what is this",
        images=[Image("image/jpeg", b"\xff\xd8jpeg")],
    )
    assert meal == Meal(name="rice", kcal=200)
    body = sent[0]
    assert body["system"] == [
        {"type": "text", "text": "system prompt", "cache_control": {"type": "ephemeral"}}
    ]
    image, text = body["messages"][0]["content"]
    assert image["source"] == {"type": "base64", "media_type": "image/jpeg", "data": "/9hqcGVn"}
    assert text == {"type": "text", "text": "what is this"}
    fmt = body["output_config"]["format"]
    assert fmt["type"] == "json_schema"
    assert set(fmt["schema"]["required"]) == {"name", "kcal"}
    usage = next(r for r in caplog.records if r.getMessage() == "model.call")
    assert (usage.input_tokens, usage.output_tokens) == (10, 5)  # type: ignore[attr-defined]
    assert "what is this" not in caplog.text


@pytest.mark.parametrize(
    "text", ['{"name": "rice"}', '{"name": "rice", "kcal": "lots"}', "not json", ""]
)
async def test_schema_mismatch_is_typed_error(text: str) -> None:
    with pytest.raises(SchemaMismatchError):
        await _complete(_client(_reply(_message(text))))


async def test_refusal_is_typed_error() -> None:
    body = _message(
        "", "refusal", stop_details={"type": "refusal", "category": "cyber", "explanation": None}
    )
    with pytest.raises(RefusalError) as exc:
        await _complete(_client(_reply(body)))
    assert exc.value.category == "cyber"


async def test_max_tokens_is_typed_error_even_if_prefix_parses() -> None:
    with pytest.raises(MaxTokensError):
        await _complete(_client(_reply(_message('{"name": "rice", "kcal": 2', "max_tokens"))))


async def test_other_stop_reason_is_typed_error() -> None:
    with pytest.raises(UnexpectedStopError):
        await _complete(_client(_reply(_message("{}", "pause_turn"))))


@pytest.mark.parametrize("status", [429, 500, 529])
async def test_retries_transient_errors(status: int) -> None:
    calls: list[int] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        if len(calls) < 3:
            return httpx2.Response(
                status,
                headers={"retry-after-ms": "1"},
                json={"type": "error", "error": {"type": "overloaded_error", "message": "busy"}},
            )
        return httpx2.Response(200, json=_message('{"name": "rice", "kcal": 1}'))

    meal = await _complete(_client(handler, max_retries=2))
    assert meal.kcal == 1
    assert len(calls) == 3


async def test_api_error_after_retries_is_typed() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            400,
            json={"type": "error", "error": {"type": "invalid_request_error", "message": "bad"}},
        )

    with pytest.raises(ModelAPIError) as exc:
        await _complete(_client(handler))
    assert isinstance(exc.value.__cause__, anthropic.BadRequestError)


async def test_real_client_cannot_reach_network() -> None:
    client = AnthropicModelClient(anthropic.AsyncAnthropic(api_key="sk-ant-fake", max_retries=0))
    with pytest.raises(ModelAPIError) as exc:
        await _complete(client)
    assert NetworkBlockedError.__name__ in repr(exc.value.__cause__.__cause__)  # type: ignore[union-attr]


def test_build_anthropic_uses_secret() -> None:
    sdk = build_anthropic(SecretStr("sk-ant-fake"))
    assert sdk.api_key == "sk-ant-fake"
    assert sdk.max_retries == MAX_RETRIES == 2
    assert sdk.timeout == REQUEST_TIMEOUT
    assert isinstance(sdk.timeout, anthropic.Timeout)
    assert sdk.timeout.read == 40.0
    assert sdk.timeout.connect == 5.0


def test_worst_case_budget_covers_every_attempt_and_backoff() -> None:
    # 3 attempts x (5 pool + 5 connect + 5 write + 40 read) + 0.5 s + 1.0 s backoff
    assert WORST_CASE_S == 166.5


def test_backoff_mirror_matches_sdk() -> None:
    from anthropic import _constants  # noqa: PLC0415

    assert _constants.INITIAL_RETRY_DELAY == SDK_INITIAL_RETRY_DELAY_S
    assert _constants.MAX_RETRY_DELAY == SDK_MAX_RETRY_DELAY_S


def test_max_tokens_sized_for_structured_output() -> None:
    assert DEFAULT_MAX_TOKENS <= 4096
