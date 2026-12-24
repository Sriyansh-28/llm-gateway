"""Telling a per-minute limit from a used-up day. Both arrive as HTTP 429."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

from gateway.providers.base import Failure

# Without a clearer sign, a wait longer than this is treated as a used-up day.
LONGEST_MINUTE_WAIT_S = 120.0

_DAY = re.compile(r"per[- ]day|\b[rt]pd\b", re.IGNORECASE)
_MINUTE = re.compile(r"per[- ]min|\b[rt]pm\b", re.IGNORECASE)
_TRY_AGAIN = re.compile(r"try again in ((?:[\d.]+(?:ms|[hms]))+)", re.IGNORECASE)
_PART = re.compile(r"([\d.]+)(ms|[hms])", re.IGNORECASE)
_UNITS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}


def classify_429(
    headers: Mapping[str, str], error: Mapping[str, Any], now: datetime
) -> tuple[Failure, float | None]:
    """Which limit was hit, and how many seconds until it is worth asking again."""
    message = str(error.get("message") or "")
    wait = _wait(headers, error, message, now)
    if _DAY.search(message):
        used_up = True
    elif _MINUTE.search(message):
        used_up = False
    else:
        used_up = wait is not None and wait > LONGEST_MINUTE_WAIT_S
    if not used_up:
        return Failure.RATE_LIMITED, wait
    if wait is None:
        midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        wait = (midnight - now).total_seconds()
    return Failure.QUOTA_USED_UP, wait


def _wait(
    headers: Mapping[str, str], error: Mapping[str, Any], message: str, now: datetime
) -> float | None:
    if (after := retry_after(headers, now)) is not None:
        return after
    metadata = error.get("metadata")
    nested = metadata.get("headers") if isinstance(metadata, dict) else None
    for source in (headers, nested if isinstance(nested, dict) else {}):
        for name in ("x-ratelimit-reset", "X-RateLimit-Reset"):
            if (reset := _until(source.get(name), now)) is not None:
                return reset
    if match := _TRY_AGAIN.search(message):  # Groq writes "try again in 7m12.5s"
        return sum(float(n) * _UNITS[u.lower()] for n, u in _PART.findall(match[1]))
    return None


def retry_after(headers: Mapping[str, str], now: datetime) -> float | None:
    """The Retry-After header: either seconds or a date."""
    value = headers.get("retry-after")
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        return max(0.0, (parsedate_to_datetime(value) - now).total_seconds())
    except (ValueError, TypeError):
        return None


def _until(value: Any, now: datetime) -> float | None:
    """OpenRouter sends the reset time in milliseconds since 1970."""
    try:
        reset = datetime.fromtimestamp(float(value) / 1000, UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    seconds = (reset - now).total_seconds()
    # Anything further off is not a time in milliseconds, so ignore it.
    return max(0.0, seconds) if seconds < 2 * 86400 and reset.year > 2020 else None
