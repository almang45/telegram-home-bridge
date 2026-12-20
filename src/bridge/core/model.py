"""Single gateway to the Anthropic Messages API: validated Pydantic objects or typed errors."""

import base64
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

import anthropic
from anthropic.types import (
    ImageBlockParam,
    Message,
    MessageParam,
    TextBlockParam,
)
from pydantic import BaseModel, SecretStr, ValidationError

log = logging.getLogger(__name__)

REQUEST_TIMEOUT_S = 60.0
# The SDK retries 408/409/429/5xx (529 overloaded included) with exponential backoff and jitter.
MAX_RETRIES = 4
DEFAULT_MAX_TOKENS = 16000

MediaType = Literal["image/jpeg", "image/png", "image/gif", "image/webp"]


class ModelError(Exception):
    """Base for every failure of a model call; callers never get partial data."""


class ModelAPIError(ModelError):
    """The API was unreachable or returned an error after retries."""


class RefusalError(ModelError):
    def __init__(self, category: str | None) -> None:
        super().__init__(f"model refused (category={category})")
        self.category = category


class MaxTokensError(ModelError):
    """Output hit max_tokens, so the JSON is truncated."""


class UnexpectedStopError(ModelError):
    def __init__(self, stop_reason: str | None) -> None:
        super().__init__(f"unexpected stop_reason={stop_reason}")
        self.stop_reason = stop_reason


class SchemaMismatchError(ModelError):
    """The response text did not validate against the requested schema."""


@dataclass(frozen=True)
class Image:
    media_type: MediaType
    data: bytes


class ModelClient(Protocol):
    async def complete[T: BaseModel](
        self,
        schema: type[T],
        *,
        model: str,
        system: str,
        prompt: str,
        images: Sequence[Image] = (),
    ) -> T: ...


def build_anthropic(api_key: SecretStr) -> anthropic.AsyncAnthropic:
    return anthropic.AsyncAnthropic(
        api_key=api_key.get_secret_value(), timeout=REQUEST_TIMEOUT_S, max_retries=MAX_RETRIES
    )


class AnthropicModelClient:
    def __init__(self, client: anthropic.AsyncAnthropic) -> None:
        self._client = client

    async def complete[T: BaseModel](
        self,
        schema: type[T],
        *,
        model: str,
        system: str,
        prompt: str,
        images: Sequence[Image] = (),
    ) -> T:
        started = time.monotonic()
        try:
            message = await self._client.messages.create(
                model=model,
                max_tokens=DEFAULT_MAX_TOKENS,
                # Stable system prompt first and cached, so repeated photos only pay for the image.
                system=[_cached_text(system)],
                messages=[_user_message(prompt, images)],
                output_config={
                    "format": {"type": "json_schema", "schema": anthropic.transform_schema(schema)}
                },
            )
        except anthropic.APIError as exc:
            log.error(
                "model.call_failed",
                extra={
                    "model": model,
                    "error": type(exc).__name__,
                    "duration_ms": _ms_since(started),
                },
            )
            raise ModelAPIError(f"{type(exc).__name__} from Messages API") from exc
        _log_usage(message, started)
        return _validated(schema, message)


def _cached_text(text: str) -> TextBlockParam:
    return {"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}


def _user_message(prompt: str, images: Sequence[Image]) -> MessageParam:
    blocks: list[ImageBlockParam | TextBlockParam] = [
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": img.media_type,
                "data": base64.standard_b64encode(img.data).decode("ascii"),
            },
        }
        for img in images
    ]
    blocks.append({"type": "text", "text": prompt})
    return {"role": "user", "content": blocks}


def _validated[T: BaseModel](schema: type[T], message: Message) -> T:
    # Check stop_reason before parsing: a refusal or truncation must never look like data.
    match message.stop_reason:
        case "end_turn":
            pass
        case "refusal":
            category = message.stop_details.category if message.stop_details else None
            raise RefusalError(category)
        case "max_tokens":
            raise MaxTokensError(f"output truncated at max_tokens for {message.model}")
        case other:
            raise UnexpectedStopError(other)
    text = "".join(block.text for block in message.content if block.type == "text")
    try:
        return schema.model_validate_json(text)
    except ValidationError as exc:
        # Error locations only: the model output may echo user content.
        locs = sorted({".".join(map(str, e["loc"])) or "<root>" for e in exc.errors()})
        raise SchemaMismatchError(f"response does not match {schema.__name__}: {locs}") from None


def _log_usage(message: Message, started: float) -> None:
    usage = message.usage
    log.info(
        "model.call",
        extra={
            "model": message.model,
            "stop_reason": message.stop_reason,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "cache_read_input_tokens": usage.cache_read_input_tokens,
            "cache_creation_input_tokens": usage.cache_creation_input_tokens,
            "duration_ms": _ms_since(started),
            "request_id": message._request_id,
        },
    )


def _ms_since(started: float) -> int:
    return round((time.monotonic() - started) * 1000)
