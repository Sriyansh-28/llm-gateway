"""The fake provider: an httpx transport that answers in OpenAI's format without a network.

Everything above the socket is the real provider code, so parsing, timeouts and error handling are
what the tests exercise. A test queues replies with `script`; otherwise the config's reply is used.
"""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict, deque
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any

import httpx

from gateway.config import FakeReply


class FakeTransport(httpx.AsyncBaseTransport):
    def __init__(self, defaults: dict[str, FakeReply]) -> None:
        self.defaults = defaults
        self.queues: dict[str, deque[FakeReply]] = defaultdict(deque)
        self.requests: list[dict[str, Any]] = []
        self.closed_early = 0

    def script(self, model_id: str, *replies: FakeReply) -> None:
        """Queue replies for a model. When the queue is empty, the default answers."""
        self.queues[model_id].extend(replies)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(await request.aread())
        self.requests.append(body)
        queue = self.queues[body["model"]]
        reply = queue.popleft() if queue else self.defaults[body["model"]]
        allowed = request.extensions["timeout"]["connect"]
        await asyncio.sleep(min(reply.connect_s, allowed))
        if reply.connect_s > allowed:
            raise httpx.ConnectTimeout("fake", request=request)
        if reply.status != 200:
            error = reply.body or {"error": {"message": f"fake {reply.status}"}}
            return httpx.Response(reply.status, headers=reply.headers, json=error)
        parts = self._sse(body, reply) if body.get("stream") else self._whole(body, reply)
        return httpx.Response(200, headers=reply.headers, stream=_Body(parts, self))

    @staticmethod
    def _words(body: dict[str, Any], reply: FakeReply) -> tuple[list[str], str, dict[str, int]]:
        words = [w if i == 0 else " " + w for i, w in enumerate(reply.text.split(" "))]
        limit = body.get("max_tokens") or body.get("max_completion_tokens") or len(words)
        prompt = sum(len(str(m.get("content") or "").split()) for m in body["messages"])
        kept = words[:limit]
        usage = {
            "prompt_tokens": prompt,
            "completion_tokens": len(kept),
            "total_tokens": prompt + len(kept),
        }
        return kept, "length" if limit < len(words) else "stop", usage

    async def _whole(self, body: dict[str, Any], reply: FakeReply) -> AsyncGenerator[bytes]:
        words, finish, usage = self._words(body, reply)
        await asyncio.sleep(reply.first_token_s + reply.per_token_s * (len(words) - 1))
        message = {"role": "assistant", "content": "".join(words)}
        whole = reply.body or {
            "id": "chatcmpl-fake",
            "object": "chat.completion",
            "created": 0,
            "model": body["model"],
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        }
        if reply.report_usage and reply.body is None:
            whole["usage"] = usage
        raw = json.dumps(whole).encode()
        if reply.cut_after is not None:
            yield raw[: len(raw) // 2]
            raise httpx.RemoteProtocolError("fake cut-off")
        yield raw

    async def _sse(self, body: dict[str, Any], reply: FakeReply) -> AsyncGenerator[bytes]:
        words, finish, usage = self._words(body, reply)

        def event(choices: list[dict[str, Any]], **extra: Any) -> bytes:
            chunk = {
                "id": "chatcmpl-fake",
                "object": "chat.completion.chunk",
                "created": 0,
                "model": body["model"],
                "choices": choices,
                **extra,
            }
            return b"data: " + json.dumps(chunk).encode() + b"\n\n"

        def delta(content: dict[str, Any], finish_reason: str | None = None) -> bytes:
            return event([{"index": 0, "delta": content, "finish_reason": finish_reason}])

        yield b": FAKE PROCESSING\n\n"
        yield delta({"role": "assistant", "content": ""})
        await asyncio.sleep(reply.first_token_s)
        for i, word in enumerate(words):
            if i == reply.cut_after:
                raise httpx.RemoteProtocolError("fake cut-off")
            if i == reply.error_after:
                yield event([], error={"code": 502, "message": "fake mid-stream error"})
                return
            if i:
                await asyncio.sleep(reply.per_token_s)
            yield delta({"content": word})
        yield delta({}, finish)
        if reply.report_usage and body.get("stream_options", {}).get("include_usage"):
            yield event([], usage=usage)
        yield b"data: [DONE]\n\n"


class _Body(httpx.AsyncByteStream):
    def __init__(self, parts: AsyncGenerator[bytes], transport: FakeTransport) -> None:
        self._parts = parts
        self._transport = transport
        self._done = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for part in self._parts:
            yield part
        self._done = True

    async def aclose(self) -> None:
        if not self._done:
            self._transport.closed_early += 1
        await self._parts.aclose()
