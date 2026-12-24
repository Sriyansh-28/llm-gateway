"""The record of every call, and the budget it draws on.

A call's row is also its reservation. Opening it reserves the most the call could use. Closing it
replaces that with what the call did use. If the gateway dies in between, the row stays open, and
stops counting once `expires_at` passes. No cleanup job has to run for that.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy import Date, Engine, cast, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.exc import OperationalError

from gateway.config import DataClass
from gateway.db import api_keys, budget_days, calls

log = logging.getLogger("gateway.ledger")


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


class BudgetRefused(Exception):
    def __init__(self, unit: str, limit: int, used: int, held: int, needed: int) -> None:
        super().__init__(f"daily {unit} limit")
        self.unit, self.limit, self.used, self.held, self.needed = unit, limit, used, held, needed

    @property
    def only_held(self) -> bool:
        """Would it fit once the calls in progress are done? Most use less than they hold."""
        return self.used + self.needed <= self.limit


class Ledger:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def open(
        self,
        *,
        request_id: str,
        key_id: int,
        asked_for: str,
        stream: bool,
        data_class: DataClass,
        tokens: int,
        cost_nusd: int,
        ttl_s: float,
    ) -> uuid.UUID:
        """Reserve the worst case, or raise BudgetRefused. A refusal is recorded too."""
        call_id = uuid.uuid4()
        with self._engine.begin() as conn:
            # This locks the key's row for today until the commit, so calls on one key take turns.
            today = cast(func.timezone("UTC", func.now()), Date)
            row = conn.execute(
                upsert(budget_days)
                .values(key_id=key_id, day=today, used_tokens=0, used_cost_nusd=0)
                .on_conflict_do_update(
                    index_elements=[budget_days.c.key_id, budget_days.c.day],
                    set_={"used_tokens": budget_days.c.used_tokens},
                )
                .returning(budget_days)
            ).one()
            # A new statement sees everything committed before the lock was granted.
            still_open = (
                calls.c.key_id == key_id,
                calls.c.day == row.day,
                calls.c.status == "open",
                calls.c.expires_at > func.now(),
            )
            held = conn.execute(
                select(
                    func.coalesce(func.sum(calls.c.reserved_tokens), 0).label("tokens"),
                    func.coalesce(func.sum(calls.c.reserved_cost_nusd), 0).label("cost"),
                ).where(*still_open)
            ).one()
            limits = conn.execute(
                select(api_keys.c.daily_tokens, api_keys.c.daily_cost_nusd).where(
                    api_keys.c.id == key_id
                )
            ).one()
            refused = None
            for unit, limit, used, holding, needed in (
                ("token", limits.daily_tokens, row.used_tokens, held.tokens, tokens),
                ("cost", limits.daily_cost_nusd, row.used_cost_nusd, held.cost, cost_nusd),
            ):
                if limit is not None and used + holding + needed > limit:
                    refused = BudgetRefused(unit, limit, used, int(holding), needed)
                    if not refused.only_held:
                        break
            conn.execute(
                insert(calls).values(
                    id=call_id,
                    request_id=request_id,
                    key_id=key_id,
                    asked_for=asked_for,
                    stream=stream,
                    data_class=data_class,
                    status="refused" if refused else "open",
                    error_code=refused and refusal_code(refused),
                    day=row.day,
                    reserved_tokens=tokens,
                    reserved_cost_nusd=cost_nusd,
                    expires_at=func.now() + func.make_interval(0, 0, 0, 0, 0, 0, ttl_s),
                    finished_at=func.now() if refused else None,
                )
            )
        if refused:
            raise refused
        return call_id

    def close(self, call_id: uuid.UUID, outcome: Outcome) -> None:
        """Swap the reservation for the real use. Closing a second time changes nothing."""
        with self._engine.begin() as conn:
            row = conn.execute(
                update(calls)
                .where(calls.c.id == call_id, calls.c.status == "open")
                .values(**vars(outcome), finished_at=func.now())
                .returning(calls.c.key_id, calls.c.day)
            ).one_or_none()
            if row is None:
                return
            conn.execute(
                update(budget_days)
                .where(budget_days.c.key_id == row.key_id, budget_days.c.day == row.day)
                .values(
                    used_tokens=budget_days.c.used_tokens
                    + outcome.prompt_tokens
                    + outcome.completion_tokens,
                    used_cost_nusd=budget_days.c.used_cost_nusd + outcome.cost_nusd,
                )
            )

    def close_or_log(self, call_id: uuid.UUID, outcome: Outcome) -> None:
        """The caller has their answer by now, so a database hiccup must not turn it into an error.

        If the database stays away, the reservation expires and the use goes uncounted.
        """
        for pause in (0.2, 1.0, None):
            try:
                self.close(call_id, outcome)
                return
            except OperationalError:
                if pause is None:
                    log.exception("call not closed", extra={"fields": {"call_id": call_id}})
                else:
                    time.sleep(pause)


def refusal_code(refused: BudgetRefused) -> str:
    return "budget_held" if refused.only_held else "insufficient_quota"
