from datetime import UTC, datetime

import httpx
import pytest

from gateway.providers.base import Failure
from gateway.providers.limits import classify_429

NOW = datetime(2026, 12, 24, 18, 0, tzinfo=UTC)
MINUTE, DAY = Failure.RATE_LIMITED, Failure.QUOTA_USED_UP


def ms(hour: int, minute: int) -> str:
    return str(int(datetime(2026, 12, 24, hour, minute, tzinfo=UTC).timestamp() * 1000))


@pytest.mark.parametrize(
    ("headers", "message", "expected"),
    [
        # Groq
        ({"retry-after": "7"}, "Limit on tokens per minute (TPM). Try again in 7.2s", (MINUTE, 7)),
        ({"retry-after": "430"}, "Limit reached on requests per day (RPD).", (DAY, 430)),
        ({}, "Limit reached on tokens per day (TPD). Please try again in 7m12.5s.", (DAY, 432.5)),
        ({}, "Rate limit on RPM. Please try again in 500ms", (MINUTE, 0.5)),
        # OpenRouter
        ({"X-RateLimit-Reset": ms(18, 1)}, "Exceeded: free-models-per-min.", (MINUTE, 60)),
        ({"X-RateLimit-Reset": ms(23, 0)}, "Rate limit exceeded", (DAY, 5 * 3600)),
        ({"X-RateLimit-Reset": ms(18, 1)}, "Rate limit exceeded", (MINUTE, 60)),
        # No reset time: a day ends at midnight UTC
        ({}, "free-models-per-day", (DAY, 6 * 3600)),
        ({}, "", (MINUTE, None)),
        # Other forms and nonsense
        ({"retry-after": "Thu, 24 Dec 2026 18:00:30 GMT"}, "", (MINUTE, 30)),
        ({"retry-after": "soon", "X-RateLimit-Reset": "nope"}, "", (MINUTE, None)),
        ({"X-RateLimit-Reset": "5"}, "", (MINUTE, None)),
    ],
)  # fmt: skip
def test_which_limit(headers, message, expected):
    assert classify_429(httpx.Headers(headers), {"message": message}, NOW) == expected


def test_reset_time_inside_the_error_body():
    error = {"message": "x", "metadata": {"headers": {"X-RateLimit-Reset": ms(23, 0)}}}
    assert classify_429(httpx.Headers(), error, NOW) == (DAY, 5 * 3600)
