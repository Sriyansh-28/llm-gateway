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

from sqlalchemy import Date, Engine, and_, bindparam, cast, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.exc import OperationalError

from gateway.config import DataClass
from gateway.db import api_keys, budget_days, calls

log = logging.getLogger("gateway.ledger")

# Built once: putting a statement together costs more CPU than sending it.

# Creates or fetches the key's row for today (UTC), and locks it until the commit either way.
_LOCK_TODAY = (
    upsert(budget_days)
    .values(
        key_id=bindparam("key"),
        day=cast(func.timezone("UTC", func.now()), Date),
        used_tokens=0,
        used_cost_nusd=0,
    )
    .on_conflict_do_update(
        index_elements=[budget_days.c.key_id, budget_days.c.day],
        set_={"used_tokens": budget_days.c.used_tokens},
    )
    .returning(budget_days)
)
_LIMITS_AND_HELD = (
    select(
        api_keys.c.daily_tokens,
        api_keys.c.daily_cost_nusd,
        func.coalesce(func.sum(calls.c.reserved_tokens), 0).label("held_tokens"),
        func.coalesce(func.sum(calls.c.reserved_cost_nusd), 0).label("held_cost"),
    )
    .select_from(
        api_keys.outerjoin(
            calls,
            and_(
                calls.c.key_id == api_keys.c.id,
                calls.c.day == bindparam("today"),
                calls.c.status == "open",
                calls.c.expires_at > func.now(),
            ),
        )
    )
    .where(api_keys.c.id == bindparam("key"))
    .group_by(api_keys.c.id)
)
_FINISH = (
    update(calls)
    .where(calls.c.id == bindparam("call"), calls.c.status == "open")
    .returning(calls.c.key_id, calls.c.day)
)
_CHARGE = (
    update(budget_days)
    .where(budget_days.c.key_id == bindparam("key"), budget_days.c.day == bindparam("on"))
    .values(
        used_tokens=budget_days.c.used_tokens + bindparam("tokens"),
        used_cost_nusd=budget_days.c.used_cost_nusd + bindparam("cost"),
    )
)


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
            # Calls on one key take turns from here to the commit.
            row = conn.execute(_LOCK_TODAY, {"key": key_id}).one()
            # A new statement sees everything committed before the lock was granted.
            now = conn.execute(_LIMITS_AND_HELD, {"key": key_id, "today": row.day}).one()
            refused = None
            for unit, limit, used, holding, needed in (
                ("token", now.daily_tokens, row.used_tokens, now.held_tokens, tokens),
                ("cost", now.daily_cost_nusd, row.used_cost_nusd, now.held_cost, cost_nusd),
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
                _FINISH.values(**vars(outcome), finished_at=func.now()), {"call": call_id}
            ).one_or_none()
            if row is None:
                return
            used = outcome.prompt_tokens + outcome.completion_tokens
            conn.execute(
                _CHARGE,
                {"key": row.key_id, "on": row.day, "tokens": used, "cost": outcome.cost_nusd},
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
