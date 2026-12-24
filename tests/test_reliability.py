"""Slow, failing, rate-limited and cut-off providers. "alpha" is tried first, then "beta"."""

import time

import openai
import pytest

from gateway.config import FakeReply
from gateway.providers.base import Failure, ProviderError
from gateway.reliability import Breaker, Health

HI = [{"role": "user", "content": "hi"}]
ERROR = FakeReply(status=500)
MINUTE = FakeReply(status=429, headers={"retry-after": "0.3"})
DAY = FakeReply(status=429, body={"error": {"message": "requests per day (RPD)"}})
BOTH_WAYS = pytest.mark.parametrize("stream", [False, True])


def answered(response) -> str:
    assert response.status_code == 200, response.text
    return response.headers["x-gateway-model"]


def trail(gateway, index=0, count=1):
    return [(a["model"], a["result"]) for a in gateway.calls(count)[index].attempts]


# Failing


@BOTH_WAYS
def test_a_passing_failure_is_retried_on_the_same_model(gateway, stream):
    gateway.fake("alpha").script("one", ERROR)
    assert answered(gateway.ask(stream=stream)) == "alpha/one"
    assert trail(gateway) == [("alpha/one", "server_error"), ("alpha/one", "ok")]


@BOTH_WAYS
def test_a_lasting_failure_falls_back(gateway, stream):
    gateway.fake("alpha").script("one", ERROR, ERROR)
    response = gateway.ask(stream=stream)
    assert answered(response) == "beta/one"
    assert response.headers["x-gateway-tries"] == "3"
    assert "beta" in response.text
    assert "alpha" not in response.text


def test_when_everything_fails_the_caller_gets_a_502(gateway):
    gateway.fake("alpha").script("one", ERROR, ERROR)
    gateway.fake("beta").script("one", ERROR, ERROR)
    response = gateway.ask()
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "server_error"
    call = gateway.calls()[0]
    assert (call.status, call.cost_nusd, len(call.attempts)) == ("error", 0, 4)


def test_a_bad_request_is_never_retried(gateway):
    gateway.fake("alpha").script("one", FakeReply(status=400))
    assert gateway.ask().status_code == 400
    assert len(gateway.fake("alpha").requests) == 1
    assert gateway.fake("beta").requests == []


@pytest.mark.parametrize("status", [401, 404])
def test_a_dead_key_or_model_goes_straight_to_the_next(gateway, status):
    gateway.fake("alpha").script("one", FakeReply(status=status))
    assert answered(gateway.ask()) == "beta/one"
    assert len(gateway.fake("alpha").requests) == 1


def test_a_named_model_has_no_fallback(gateway):
    gateway.fake("alpha").script("one", ERROR, ERROR)
    assert gateway.ask("alpha/one").status_code == 502
    assert gateway.fake("beta").requests == []


# Slow. The test limits are 0.2 s to connect, 0.4 s to the first token, 1 s for a whole reply.


@BOTH_WAYS
def test_slow_to_connect(gateway, stream):
    slow = FakeReply(connect_s=5)
    gateway.fake("alpha").script("one", slow, slow)
    started = time.monotonic()
    assert answered(gateway.ask(stream=stream)) == "beta/one"
    assert time.monotonic() - started < 2
    assert trail(gateway)[0] == ("alpha/one", "connect_timeout")


def test_slow_to_the_first_token(gateway):
    gateway.fake("alpha").script("one", FakeReply(first_token_s=5))
    assert answered(gateway.ask(stream=True)) == "beta/one"
    assert trail(gateway) == [("alpha/one", "first_token_timeout"), ("beta/one", "ok")]
    assert gateway.fake("alpha").closed_early == 1


def test_a_whole_reply_that_takes_too_long(gateway):
    gateway.fake("alpha").script("one", FakeReply(first_token_s=5))
    assert answered(gateway.ask()) == "beta/one"
    assert trail(gateway)[0] == ("alpha/one", "total_timeout")


def test_the_whole_request_has_a_limit_too(gateway):
    gateway.fake("alpha").script("one", FakeReply(first_token_s=5))
    gateway.fake("alpha").script("two", FakeReply(first_token_s=5))
    started = time.monotonic()
    response = gateway.ask("same-provider")
    assert response.status_code == 504
    assert response.json()["error"]["code"] == "total_timeout"
    assert time.monotonic() - started < 4


def test_a_stream_that_never_ends_is_stopped(gateway):
    gateway.fake("alpha").script("one", FakeReply(text="w " * 49, per_token_s=0.1))
    with pytest.raises(openai.APIError, match="total_timeout"):
        list(gateway.sdk.chat.completions.create(model="auto", messages=HI, stream=True))
    call = gateway.calls()[0]
    assert (call.status, call.error_code) == ("error", "total_timeout")
    assert 1 < call.completion_tokens < 15


# Cut off


def test_cut_off_before_the_first_token_falls_back(gateway):
    cut = FakeReply(cut_after=0)
    gateway.fake("alpha").script("one", cut, cut)
    assert answered(gateway.ask(stream=True)) == "beta/one"


def test_cut_off_after_the_first_token_never_switches(gateway):
    gateway.fake("alpha").script("one", FakeReply(text="a b c d", cut_after=2))
    text = ""
    with pytest.raises(openai.APIError, match="cut_off"):
        for chunk in gateway.sdk.chat.completions.create(model="auto", messages=HI, stream=True):
            text += chunk.choices[0].delta.content or ""
    assert text == "a b"
    assert len(gateway.fake("alpha").requests) == 1
    assert gateway.fake("beta").requests == []


def test_a_whole_reply_cut_off_is_retried(gateway):
    gateway.fake("alpha").script("one", FakeReply(cut_after=1))
    assert answered(gateway.ask()) == "alpha/one"
    assert trail(gateway) == [("alpha/one", "cut_off"), ("alpha/one", "ok")]


# Rate limited


@BOTH_WAYS
def test_a_minute_limit_falls_back_at_once_and_ends_by_itself(gateway, stream):
    gateway.fake("alpha").script("one", MINUTE)
    assert answered(gateway.ask(stream=stream)) == "beta/one"
    assert answered(gateway.ask(stream=stream)) == "beta/one"
    assert len(gateway.fake("alpha").requests) == 1
    time.sleep(0.35)
    assert answered(gateway.ask(stream=stream)) == "alpha/one"


def test_a_minute_limit_is_waited_out_when_there_is_nothing_else(gateway):
    gateway.fake("alpha").script("one", MINUTE)
    started = time.monotonic()
    assert answered(gateway.ask("alpha/one")) == "alpha/one"
    assert time.monotonic() - started >= 0.3


def test_a_wait_that_is_too_long_becomes_a_429_with_retry_after(gateway):
    gateway.fake("alpha").script("one", FakeReply(status=429, headers={"retry-after": "50"}))
    for _ in range(2):  # the second time the gateway already knows and does not ask
        response = gateway.ask("alpha/one")
        assert response.status_code == 429
        assert 49 <= int(response.headers["retry-after"]) <= 51
    assert len(gateway.fake("alpha").requests) == 1


def test_a_used_up_day_is_skipped_until_it_resets(gateway):
    gateway.fake("alpha").script("one", DAY)
    assert answered(gateway.ask()) == "beta/one"
    assert answered(gateway.ask()) == "beta/one"
    assert len(gateway.fake("alpha").requests) == 1
    response = gateway.ask("alpha/one")
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "quota_used_up"
    assert response.headers["x-should-retry"] == "false"


def test_limits_cover_the_model_or_the_whole_provider(config):
    config = config.model_copy(
        update={"models": {**config.models, "beta/two": config.models["beta/one"]}}
    )
    health = Health(config, clock=lambda: 0.0)
    used_up = ProviderError(Failure.QUOTA_USED_UP, "", retry_after=60)
    health.failed("alpha/one", used_up)
    health.failed("beta/one", used_up)
    assert health.blocked("alpha/two") is None
    assert health.blocked("beta/two") == (Failure.QUOTA_USED_UP, 60)


# Circuit breaker


def test_a_model_that_keeps_failing_is_left_alone_then_tried_again(gateway):
    alpha = gateway.fake("alpha")
    alpha.script("one", *[ERROR] * 3)
    assert answered(gateway.ask()) == "beta/one"  # two failures
    assert answered(gateway.ask()) == "beta/one"  # the third opens the breaker
    assert answered(gateway.ask()) == "beta/one"
    assert len(alpha.requests) == 3
    response = gateway.ask("alpha/one")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "no_provider_available"
    time.sleep(0.5)
    assert answered(gateway.ask()) == "alpha/one"


class Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


def test_breaker_lets_one_probe_through():
    clock = Clock()
    breaker = Breaker(threshold=2, cooldown_s=10, clock=clock)
    breaker.failed()
    assert breaker.allows()
    breaker.failed()
    assert not breaker.allows()
    clock.now = 10
    assert breaker.allows()
    breaker.begin()
    assert not breaker.allows()  # one at a time
    breaker.failed()
    assert not breaker.allows()  # and a failed probe starts the wait again
    clock.now = 20
    breaker.begin()
    breaker.abandoned()  # a caller who left proves nothing, so the next one may probe
    assert breaker.allows()
    breaker.begin()
    breaker.succeeded()
    breaker.failed()
    assert breaker.allows()


def test_failures_only_count_in_a_row():
    breaker = Breaker(threshold=2, cooldown_s=10, clock=Clock())
    for _ in range(5):
        breaker.failed()
        breaker.succeeded()
    assert breaker.allows()


def test_streams_that_break_half_way_open_the_breaker(gateway):
    gateway.fake("alpha").script("one", *[FakeReply(text="a b c", cut_after=1)] * 3)
    for _ in range(3):
        assert "cut_off" in gateway.ask(stream=True).text
    gateway.calls(3)
    assert answered(gateway.ask(stream=True)) == "beta/one"


def test_a_caller_who_leaves_does_not_block_the_probe(gateway):
    alpha = gateway.fake("alpha")
    alpha.script("one", ERROR, ERROR, ERROR, FakeReply(text="w " * 40, per_token_s=0.02))
    gateway.ask()
    gateway.ask()
    time.sleep(0.5)
    probe = gateway.sdk.chat.completions.create(model="auto", messages=HI, stream=True)
    next(iter(probe))
    probe.close()
    gateway.calls(3)
    assert answered(gateway.ask()) == "alpha/one"


@pytest.mark.parametrize(
    ("reply", "result"),
    [
        (FakeReply(text="a b c d", per_token_s=0.1), "ok"),
        (FakeReply(text="a b c d", per_token_s=0.1, cut_after=3), "cut_off"),
    ],
)
def test_the_trail_says_how_a_stream_ended_not_how_it_began(gateway, reply, result):
    gateway.fake("alpha").script("one", reply)
    gateway.ask(stream=True)
    attempt = gateway.calls()[0].attempts[0]
    assert attempt["result"] == result
    assert attempt["ms"] >= 180  # the whole stream, not the time to the first token


def test_the_trail_says_when_the_caller_left(gateway):
    gateway.fake("alpha").script("one", FakeReply(text="w " * 40, per_token_s=0.03))
    stream = gateway.sdk.chat.completions.create(model="auto", messages=HI, stream=True)
    next(iter(stream))
    stream.close()
    assert gateway.calls()[0].attempts[0]["result"] == "disconnected"
