"""Server-sent events to a caller who may leave at any moment."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import anyio
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

DONE = b"data: [DONE]\n\n"


def event(data: dict[str, Any]) -> bytes:
    return b"data: " + json.dumps(data, ensure_ascii=False).encode() + b"\n\n"


class EventStream(Response):
    """Sends events and always calls `on_close`, however the response ends.

    Starlette's StreamingResponse leaves cleanup to the generator's own `finally`, which never runs
    if the caller leaves before the first event is read.
    """

    media_type = "text/event-stream"

    def __init__(
        self,
        events: AsyncIterator[bytes],
        on_close: Callable[[], Awaitable[None]],
        *,
        max_seconds: float,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(headers={"Cache-Control": "no-cache", **(headers or {})})
        del self.headers["content-length"]
        self._events = events
        self._on_close = on_close
        self._max_seconds = max_seconds

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def leave_when_caller_does(cancel: anyio.CancelScope) -> None:
            while (await receive())["type"] != "http.disconnect":
                pass
            cancel.cancel()

        try:
            # The time limit covers a caller who stays connected but stops reading.
            with anyio.move_on_after(self._max_seconds):
                async with anyio.create_task_group() as tasks:
                    tasks.start_soon(leave_when_caller_does, tasks.cancel_scope)
                    await send(
                        {
                            "type": "http.response.start",
                            "status": self.status_code,
                            "headers": self.raw_headers,
                        }
                    )
                    async for item in self._events:
                        await send({"type": "http.response.body", "body": item, "more_body": True})
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
                    tasks.cancel_scope.cancel()
        finally:
            with anyio.CancelScope(shield=True):
                await self._on_close()
