"""A provider that speaks OpenAI's API, as Groq and OpenRouter do."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import httpx

from gateway.config import Timeouts
from gateway.providers.base import Failure, ProviderError
from gateway.providers.limits import classify_429, retry_after

Json = dict[str, Any]
MAX_ERROR_BYTES = 64 * 1024


class OpenAIProvider:
    def __init__(
        self,
        name: str,
        base_url: str,
        api_key: str | None,
        *,
        max_tokens_field: str = "max_tokens",
        extra_body: Json | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.name = name
        self.max_tokens_field = max_tokens_field
        self.extra_body = extra_body or {}
        self.transport = transport
        self._client = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
            transport=transport,
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def _body(self, model_id: str, payload: Json, stream: bool) -> Json:
        body = {**payload, **self.extra_body, "model": model_id}
        if "max_tokens" in body and self.max_tokens_field != "max_tokens":
            body[self.max_tokens_field] = body.pop("max_tokens")
        if stream:
            body["stream"] = True
            body["stream_options"] = {"include_usage": True}
        return body

    @asynccontextmanager
    async def _post(self, body: Json, timeouts: Timeouts) -> AsyncIterator[httpx.Response]:
        # Only connecting is timed here. The caller times the first token and the whole reply.
        timeout = httpx.Timeout(None, connect=timeouts.connect_s, pool=timeouts.connect_s)
        try:
            async with self._client.stream(
                "POST", "/chat/completions", json=body, timeout=timeout
            ) as response:
                if response.status_code != 200:
                    raise await _error_from(response)
                yield response
        except (httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            raise ProviderError(Failure.CONNECT_TIMEOUT, "connecting took too long") from exc
        except httpx.RemoteProtocolError as exc:
            raise ProviderError(Failure.CUT_OFF, "the connection closed early") from exc
        except httpx.HTTPError as exc:
            raise ProviderError(Failure.NETWORK, type(exc).__name__) from exc

    async def complete(self, model_id: str, payload: Json, timeouts: Timeouts) -> Json:
        try:
            async with (
                asyncio.timeout(timeouts.total_s),
                self._post(self._body(model_id, payload, stream=False), timeouts) as response,
            ):
                await response.aread()
        except TimeoutError as exc:
            raise ProviderError(Failure.TOTAL_TIMEOUT, "the reply took too long") from exc
        reply = _json(response.content)
        # OpenRouter can answer 200 with an error inside.
        if isinstance(reply.get("error"), dict):
            raise _error_from_body(200, reply, response.headers)
        if not reply.get("choices"):
            raise ProviderError(Failure.SERVER, "the reply had no choices", status=200)
        return reply

    async def stream(
        self, model_id: str, payload: Json, timeouts: Timeouts
    ) -> AsyncGenerator[Json]:
        """Yield chunks. Ending without a finish_reason counts as cut off, not as done."""
        finished = False
        async with self._post(self._body(model_id, payload, stream=True), timeouts) as response:
            async for line in response.aiter_lines():
                # Lines starting with ":" are comments that keep the connection open.
                if not line.startswith("data:"):
                    continue
                data = line.removeprefix("data:").strip()
                if data == "[DONE]":
                    break
                chunk = _json(data)
                if isinstance(chunk.get("error"), dict):
                    raise _error_from_body(200, chunk, response.headers)
                finished = finished or any(c.get("finish_reason") for c in _choices(chunk))
                yield chunk
        if not finished:
            raise ProviderError(Failure.CUT_OFF, "the reply stopped before it was finished")


def _choices(chunk: Json) -> list[Json]:
    return chunk.get("choices") or []


def _json(raw: bytes | str) -> Json:
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise ProviderError(Failure.SERVER, "the reply was not JSON", status=200) from exc
    if not isinstance(value, dict):
        raise ProviderError(Failure.SERVER, "the reply was not a JSON object", status=200)
    return value


async def _error_from(response: httpx.Response) -> ProviderError:
    raw = b""
    async for part in response.aiter_bytes():
        raw += part
        if len(raw) > MAX_ERROR_BYTES:
            break
    try:
        body = json.loads(raw)
    except ValueError:
        body = {}
    return _error_from_body(
        response.status_code, body if isinstance(body, dict) else {}, response.headers
    )


def _error_from_body(status: int, body: Json, headers: httpx.Headers) -> ProviderError:
    error = body.get("error")
    error = error if isinstance(error, dict) else {}
    message = str(error.get("message") or f"HTTP {status}")
    if status == 200:  # an error inside a 200, or in the middle of a stream
        code = error.get("code")
        status = code if isinstance(code, int) else 502
    failures = {
        400: Failure.BAD_REQUEST,
        401: Failure.REFUSED_KEY,
        402: Failure.REFUSED_KEY,
        403: Failure.REFUSED_KEY,
        404: Failure.MODEL_GONE,
        413: Failure.BAD_REQUEST,
        422: Failure.BAD_REQUEST,
    }
    now = datetime.now(UTC)
    if status == 429:
        failure, wait = classify_429(headers, error, now)
    else:
        failure, wait = failures.get(status, Failure.SERVER), retry_after(headers, now)
    return ProviderError(failure, message, status=status, retry_after=wait)
