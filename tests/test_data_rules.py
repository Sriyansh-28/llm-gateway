"""Private requests never reach a provider that may use them. Here "beta" may."""

import itertools
import time

import pytest
from conftest import TEST_CONFIG
from pydantic import ValidationError

from gateway.config import FakeReply, load_config, parse_config

PUBLIC = {"X-Data-Class": "public"}
MINUTE = FakeReply(status=429, headers={"retry-after": "60"})
FAILURES = {
    "error": [FakeReply(status=500)] * 2,
    "minute limit": [MINUTE],
    "day limit": [FakeReply(status=429, body={"error": {"message": "per day"}})],
    "dead key": [FakeReply(status=401)],
    "model gone": [FakeReply(status=404)],
    "slow to connect": [FakeReply(connect_s=5)] * 2,
    "slow": [FakeReply(first_token_s=5)] * 2,
    "cut off": [FakeReply(cut_after=0)] * 2,
}


@pytest.fixture
def config():
    return parse_config(
        TEST_CONFIG.replace("beta: { kind: fake", "beta: { kind: fake, may_use_content: true")
    )


@pytest.mark.parametrize(("failure", "stream"), list(itertools.product(FAILURES, [False, True])))
def test_no_failure_makes_a_private_request_fall_back_to_beta(gateway, failure, stream):
    gateway.fake("alpha").script("one", *FAILURES[failure])
    response = gateway.ask(stream=stream)
    assert response.status_code in {429, 502, 504}
    assert "Other providers were not tried" in response.json()["error"]["message"]
    assert gateway.fake("beta").requests == []
    assert gateway.calls()[0].data_class == "private"


def test_the_same_failure_falls_back_when_the_request_is_public(gateway):
    gateway.fake("alpha").script("one", *FAILURES["error"])
    response = gateway.ask(headers=PUBLIC)
    assert response.headers["x-gateway-model"] == "beta/one"
    assert gateway.calls()[0].data_class == "public"


def test_an_open_breaker_does_not_let_private_requests_through(gateway):
    gateway.fake("alpha").script("one", *[FakeReply(status=500)] * 3)
    for _ in range(4):
        response = gateway.ask()
    assert response.status_code == 503
    assert gateway.fake("beta").requests == []


def test_naming_the_provider_does_not_help(gateway):
    response = gateway.ask("beta/one")
    assert response.status_code == 403
    error = response.json()["error"]
    assert error["code"] == "data_policy"
    assert "beta" in error["message"]
    assert "X-Data-Class" in error["message"]
    assert gateway.ask("beta/one", headers=PUBLIC).status_code == 200


def test_a_setting_only_beta_supports_does_not_help(gateway):
    tools = [{"type": "function", "function": {"name": "f", "parameters": {}}}]
    assert gateway.ask(tools=tools).status_code == 403
    assert gateway.fake("beta").requests == []


def test_a_missing_key_at_the_safe_provider_does_not_help(gateway):
    del gateway.app.state.gateway.providers["alpha"]
    response = gateway.ask()
    assert response.status_code == 503
    assert gateway.fake("beta").requests == []


@pytest.mark.parametrize("value", ["Public", "PUBLIC", "private", "Private"])
def test_case_does_not_matter_but_only_public_opens(gateway, value):
    response = gateway.ask("beta/one", headers={"X-Data-Class": value})
    assert response.status_code == (200 if "public" in value.lower() else 403)


@pytest.mark.parametrize("value", ["", "yes", "public,private", "publlc"])
def test_a_header_that_is_not_understood_is_a_400(gateway, value):
    response = gateway.ask(headers={"X-Data-Class": value})
    assert response.status_code == 400
    assert response.json()["error"]["param"] == "X-Data-Class"


def test_two_headers_that_disagree_are_a_400(gateway):
    import httpx

    headers = [
        ("Authorization", f"Bearer {gateway.key}"),
        ("X-Data-Class", "public"),
        ("X-Data-Class", "private"),
    ]
    body = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}
    response = httpx.post(f"{gateway.url}/v1/chat/completions", json=body, headers=headers)
    assert response.status_code == 400


def test_a_private_request_can_still_wait_for_its_provider(gateway):
    gateway.fake("alpha").script("one", FakeReply(status=429, headers={"retry-after": "0.3"}))
    started = time.monotonic()
    assert gateway.ask().headers["x-gateway-model"] == "alpha/one"
    assert time.monotonic() - started >= 0.3


def test_a_real_provider_must_state_its_terms():
    real = "beta: { base_url: 'https://b.example', api_key_env: K, may_use_content: false }"
    with pytest.raises(ValidationError, match="terms"):
        parse_config(TEST_CONFIG.replace("beta: { kind: fake, limits_shared_by: provider }", real))


def test_the_shipped_config_never_plans_a_private_call_to_a_provider_that_may_use_it():
    from pathlib import Path

    from gateway.config import Features

    config = load_config(Path("config/gateway.yaml"))
    for name in [*config.routes, *config.models]:
        for model in config.models_for(name, Features(10), "private"):
            assert not config.provider_of(model).may_use_content
    assert config.providers["openrouter"].may_use_content
