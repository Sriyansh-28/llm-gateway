"""What can go wrong at a provider, in terms the gateway can act on."""

from __future__ import annotations

from enum import StrEnum


class Failure(StrEnum):
    CONNECT_TIMEOUT = "connect_timeout"
    FIRST_TOKEN_TIMEOUT = "first_token_timeout"  # noqa: S105 - not a password
    TOTAL_TIMEOUT = "total_timeout"
    NETWORK = "network"
    CUT_OFF = "cut_off"
    SERVER = "server_error"
    RATE_LIMITED = "rate_limited"  # a per-minute limit: soon over
    QUOTA_USED_UP = "quota_used_up"  # a per-day limit: skip until it resets
    CIRCUIT_OPEN = "circuit_open"  # not called at all, because it kept failing
    REFUSED_KEY = "refused_key"
    MODEL_GONE = "model_gone"
    BAD_REQUEST = "bad_request"


class ProviderError(Exception):
    """`message` is the provider's own text. It can quote the prompt, so it is never logged."""

    def __init__(
        self,
        failure: Failure,
        message: str,
        *,
        status: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(f"{failure} (status {status})")
        self.failure = failure
        self.message = message
        self.status = status
        self.retry_after = retry_after
