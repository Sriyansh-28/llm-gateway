"""The record of every call: opened before the provider is asked, closed when it is done."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy import Engine, func, insert, update

from gateway.db import calls


@dataclass
class Outcome:
    status: Literal["ok", "error", "disconnected"] = "disconnected"
    error_code: str | None = None
    model: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_nusd: int = 0
    usage_estimated: bool = False
    attempts: list[dict[str, Any]] = field(default_factory=list)
    first_token_ms: int | None = None
    total_ms: int | None = None


class Ledger:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def open(self, *, request_id: str, key_id: int, asked_for: str, stream: bool) -> uuid.UUID:
        call_id = uuid.uuid4()
        values = {
            "id": call_id,
            "request_id": request_id,
            "key_id": key_id,
            "asked_for": asked_for,
            "stream": stream,
            "status": "open",
        }
        with self._engine.begin() as conn:
            conn.execute(insert(calls).values(values))
        return call_id

    def close(self, call_id: uuid.UUID, outcome: Outcome) -> None:
        with self._engine.begin() as conn:
            conn.execute(
                update(calls)
                .where(calls.c.id == call_id, calls.c.status == "open")
                .values(**vars(outcome), finished_at=func.now())
            )
