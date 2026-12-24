"""Which model to try next, and when.

Everything here happens before the first token reaches the caller. After that, no second try.
State lives in memory: a restart costs one refused call per used-up limit to learn it again.
"""

from __future__ import annotations

import asyncio
import math
import random
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from gateway.config import Config, Retries
from gateway.providers.base import Failure, ProviderError

Clock = Callable[[], float]

# The same model would most likely fail the same way again, so go straight to the next one.
NOT_WORTH_REPEATING = {
    Failure.FIRST_TOKEN_TIMEOUT,
    Failure.TOTAL_TIMEOUT,
    Failure.REFUSED_KEY,
    Failure.MODEL_GONE,
}
LIMITS = {Failure.RATE_LIMITED, Failure.QUOTA_USED_UP}


@dataclass
class Breaker:
    """Stops calls to a model that keeps failing, then lets one through to see if it is back."""

    threshold: int
    cooldown_s: float
    clock: Clock
    _failures: int = 0
    _opened_at: float | None = None
    _probing: bool = False

    def allows(self) -> bool:
        if self._opened_at is None:
            return True
        return not self._probing and self.clock() - self._opened_at >= self.cooldown_s

    def begin(self) -> None:
        self._probing = self._opened_at is not None

    def succeeded(self) -> None:
        self._failures, self._opened_at, self._probing = 0, None, False

    def failed(self) -> None:
        self._failures += 1
        if self._probing or self._failures >= self.threshold:
            self._opened_at = self.clock()
        self._probing = False

    def abandoned(self) -> None:
        """The call ended without telling us anything about the provider."""
        self._probing = False


@dataclass
class _Limit:
    failure: Failure
    until: float


class Health:
    """What the gateway has learned about each model from its last calls."""

    def __init__(self, config: Config, clock: Clock = time.monotonic) -> None:
        self._config = config
        self._clock = clock
        self._limits: dict[str, _Limit] = {}
        rules = config.retries
        self._breakers = {
            name: Breaker(rules.breaker_failures, rules.breaker_cooldown_s, clock)
            for name in config.models
        }

    def _scope(self, name: str) -> str:
        """Groq counts each model on its own. OpenRouter counts all free models together."""
        provider = self._config.models[name].provider
        shared = self._config.providers[provider].limits_shared_by == "provider"
        return provider if shared else name

    def blocked(self, name: str) -> tuple[Failure, float] | None:
        """Why this model cannot be called now, and for how many seconds."""
        limit = self._limits.get(self._scope(name))
        if limit and (left := limit.until - self._clock()) > 0:
            return limit.failure, left
        if not self._breakers[name].allows():
            return Failure.CIRCUIT_OPEN, math.inf  # fail fast rather than wait for a probe
        return None

    def begin(self, name: str) -> None:
        self._breakers[name].begin()

    def succeeded(self, name: str) -> None:
        self._breakers[name].succeeded()

    def abandoned(self, name: str) -> None:
        self._breakers[name].abandoned()

    def failed(self, name: str, exc: ProviderError) -> None:
        if exc.failure is Failure.BAD_REQUEST:
            self._breakers[name].succeeded()  # the provider is fine, the request is not
            return
        if exc.failure in LIMITS:
            self._breakers[name].abandoned()
        else:
            self._breakers[name].failed()
        wait = exc.retry_after
        if wait is None and exc.failure is Failure.RATE_LIMITED:
            wait = self._config.retries.unknown_limit_wait_s
        if wait:
            self._limits[self._scope(name)] = _Limit(exc.failure, self._clock() + wait)


@dataclass
class Attempts:
    """The tries made for one request."""

    trail: list[dict[str, Any]] = field(default_factory=list)
    _last_started: float = 0

    def note(self, name: str, result: str, started: float) -> None:
        self._last_started = started
        self.trail.append({"model": name})
        self.end_last(result)

    def end_last(self, result: str) -> None:
        """A stream is noted at its first token, and again here when it really ends."""
        ms = round((time.monotonic() - self._last_started) * 1000)
        self.trail[-1].update(result=result, ms=ms)


async def first_success[T](
    names: Sequence[str],
    attempt: Callable[[str], Awaitable[T]],
    *,
    health: Health,
    retries: Retries,
    deadline: float,
    attempts: Attempts,
) -> tuple[str, T]:
    """Try models in order until one answers.

    The caller of this function must report the winner's final outcome to `health`, because a
    stream that starts well can still fail.
    """
    tries: Counter[str] = Counter()
    last: ProviderError | None = None
    while True:
        open_to_try = [n for n in names if tries[n] < retries.tries_per_model]
        name = next((n for n in open_to_try if health.blocked(n) is None), None)
        if name is None:
            await _wait_for_a_limit(open_to_try, health, retries, deadline, last)
            continue
        if tries[name] and not await _back_off(tries[name], retries, deadline):
            raise last or _unavailable(names, health)
        if health.blocked(name):  # another request may have found out while this one waited
            continue
        tries[name] += 1
        health.begin(name)
        started = time.monotonic()
        try:
            result = await attempt(name)
        except ProviderError as exc:
            health.failed(name, exc)
            attempts.note(name, exc.failure, started)
            if exc.failure is Failure.BAD_REQUEST:
                raise
            if exc.failure in NOT_WORTH_REPEATING:
                tries[name] = retries.tries_per_model
            last = exc
        except BaseException:
            health.abandoned(name)
            raise
        else:
            attempts.note(name, "ok", started)
            return name, result
        if time.monotonic() >= deadline:
            raise last


async def _back_off(tries: int, retries: Retries, deadline: float) -> bool:
    """Full jitter, so callers that failed together do not come back together."""
    pause = random.uniform(0, min(retries.backoff_max_s, retries.backoff_s * 2 ** (tries - 1)))
    if time.monotonic() + pause >= deadline:
        return False
    await asyncio.sleep(pause)
    return True


async def _wait_for_a_limit(
    names: Sequence[str],
    health: Health,
    retries: Retries,
    deadline: float,
    last: ProviderError | None,
) -> None:
    """Every model left is blocked. Wait if one frees up soon enough, otherwise give up."""
    soonest = min((b[1] for n in names if (b := health.blocked(n))), default=math.inf)
    # Never come back early: Retry-After is a minimum, so jitter is only added.
    pause = soonest + random.uniform(0, 0.1 + soonest * 0.1)
    if soonest > retries.max_wait_s or time.monotonic() + pause >= deadline:
        raise last or _unavailable(names, health)
    await asyncio.sleep(pause)


def _unavailable(names: Sequence[str], health: Health) -> ProviderError:
    """No call was made at all. Say when to come back if the reason is a limit."""
    reasons = [b for n in names if (b := health.blocked(n))]
    limits = [b for b in reasons if b[0] in LIMITS]
    if limits:
        failure, wait = min(limits, key=lambda b: b[1])
        return ProviderError(failure, "limit reached", retry_after=wait)
    return ProviderError(Failure.CIRCUIT_OPEN, "every model is failing")
