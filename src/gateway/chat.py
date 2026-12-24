"""Reading a chat request. Anything the gateway does not understand is a 400, never ignored."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from gateway.config import SETTINGS, DataClass, Features
from gateway.errors import GatewayError

MAX_BODY_BYTES = 1024 * 1024


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _TextPart(_Strict):
    type: Literal["text"]
    text: str


class _Message(_Strict):
    role: Literal["system", "developer", "user", "assistant", "tool"]
    content: str | list[_TextPart] | None = None
    name: str | None = None
    tool_calls: list[dict[str, Any]] | None = None
    tool_call_id: str | None = None


class _StreamOptions(_Strict):
    include_usage: bool | None = None


class _Body(_Strict):
    model: str
    messages: list[_Message] = Field(min_length=1)
    stream: bool | None = None
    stream_options: _StreamOptions | None = None
    n: Literal[1] | None = None
    max_tokens: Annotated[int, Field(ge=1)] | None = None
    max_completion_tokens: Annotated[int, Field(ge=1)] | None = None
    temperature: Annotated[float, Field(ge=0, le=2)] | None = None
    top_p: Annotated[float, Field(ge=0, le=1)] | None = None
    stop: str | list[str] | None = None
    seed: int | None = None
    response_format: dict[str, Any] | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    parallel_tool_calls: bool | None = None
    presence_penalty: Annotated[float, Field(ge=-2, le=2)] | None = None
    frequency_penalty: Annotated[float, Field(ge=-2, le=2)] | None = None
    logit_bias: dict[str, float] | None = None
    logprobs: bool | None = None
    top_logprobs: Annotated[int, Field(ge=0, le=20)] | None = None
    reasoning_effort: str | None = None
    user: str | None = None


@dataclass(frozen=True)
class ChatRequest:
    model: str
    messages: list[dict[str, Any]]
    settings: dict[str, Any]
    stream: bool
    include_usage: bool
    max_tokens: int | None
    data_class: DataClass

    @property
    def used(self) -> frozenset[str]:
        """The optional settings this request needs a model to support."""
        named = any("name" in message for message in self.messages)
        return frozenset(self.settings) | ({"messages.name"} if named else frozenset())

    @property
    def features(self) -> Features:
        return Features.of(self.messages, self.settings)

    def payload(self, default_max_tokens: int) -> dict[str, Any]:
        return {
            "messages": self.messages,
            **self.settings,
            "max_tokens": self.max_tokens or default_max_tokens,
        }


def parse_data_class(headers: Sequence[str]) -> DataClass:
    """X-Data-Class. A value that is not understood is an error, not a guess in either direction."""
    values = {value.strip().lower() for value in headers}
    if not values or values == {"private"}:
        return "private"
    if values == {"public"}:
        return "public"
    raise GatewayError(
        400, "X-Data-Class must be 'private' or 'public'.", code="invalid_value",
        param="X-Data-Class",
    )  # fmt: skip


def parse_chat(raw: bytes, data_class: DataClass = "private") -> ChatRequest:
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise GatewayError(400, "The body is not valid JSON.", code="invalid_json") from exc
    if not isinstance(data, dict):
        raise GatewayError(400, "The body must be a JSON object.", code="invalid_json")
    # To OpenAI a null setting and a missing one mean the same.
    data = {k: v for k, v in data.items() if v is not None}
    if isinstance(data.get("messages"), list):
        data["messages"] = [
            {k: v for k, v in m.items() if v is not None} if isinstance(m, dict) else m
            for m in data["messages"]
        ]
    try:
        body = _Body.model_validate(data)
    except ValidationError as exc:
        raise _explain(exc) from exc
    if body.stream_options and not body.stream:
        raise GatewayError(
            400, "stream_options needs stream to be true.", code="invalid_value",
            param="stream_options",
        )  # fmt: skip
    if body.max_tokens and body.max_completion_tokens:
        raise GatewayError(
            400, "Set max_tokens or max_completion_tokens, not both.", code="invalid_value",
            param="max_tokens",
        )  # fmt: skip
    return ChatRequest(
        model=body.model,
        # The caller's own objects, so nothing is lost by passing through the classes above.
        messages=data["messages"],
        settings={k: v for k, v in data.items() if k in SETTINGS},
        stream=bool(body.stream),
        include_usage=bool(body.stream_options and body.stream_options.include_usage),
        max_tokens=body.max_completion_tokens or body.max_tokens,
        data_class=data_class,
    )


def _explain(exc: ValidationError) -> GatewayError:
    # A union reports every branch it tried; the first error is about the likeliest one.
    first = exc.errors()[0]
    param = ".".join(str(part) for part in first["loc"])
    if first["type"] == "extra_forbidden":
        return GatewayError(
            400,
            f"This gateway does not support '{param}'. Remove it to continue.",
            code="unsupported_parameter",
            param=param,
        )
    if first["type"] == "missing":
        return GatewayError(400, f"'{param}' is required.", code="missing_parameter", param=param)
    return GatewayError(400, f"{param}: {first['msg']}", code="invalid_value", param=param)
