"""The proxy, through the official OpenAI SDK and raw HTTP, against a gateway on a real port."""

import time

import httpx
import openai
import pytest

from gateway.config import FakeReply

HI = [{"role": "user", "content": "hi there"}]


def test_sdk_without_streaming(gateway):
    reply = gateway.sdk.chat.completions.create(model="auto", messages=HI, temperature=0)
    assert reply.choices[0].message.content == "alpha says hello to you"
    assert reply.choices[0].finish_reason == "stop"
    assert reply.model == "alpha/one"
    assert (reply.usage.prompt_tokens, reply.usage.completion_tokens) == (2, 5)


def test_sdk_with_streaming(gateway):
    chunks = list(gateway.sdk.chat.completions.create(model="auto", messages=HI, stream=True))
    text = "".join(c.choices[0].delta.content or "" for c in chunks)
    assert text == "alpha says hello to you"
    assert chunks[-1].choices[0].finish_reason == "stop"
    assert all(c.usage is None for c in chunks)


def test_sdk_streaming_with_usage(gateway):
    options = {"include_usage": True}
    chunks = list(
        gateway.sdk.chat.completions.create(
            model="auto", messages=HI, stream=True, stream_options=options
        )
    )
    assert chunks[-1].choices == []
    assert chunks[-1].usage.completion_tokens == 5


def test_sdk_lists_models(gateway):
    assert {m.id for m in gateway.sdk.models.list()} >= {"auto", "alpha/one"}


def test_tokens_arrive_as_they_are_made(gateway):
    gateway.fake("alpha").script("one", FakeReply(text="a b c d", per_token_s=0.1))
    started = time.perf_counter()
    arrivals = [
        time.perf_counter() - started
        for c in gateway.sdk.chat.completions.create(model="auto", messages=HI, stream=True)
        if c.choices[0].delta.content
    ]
    assert len(arrivals) == 4
    assert arrivals[-1] - arrivals[0] > 0.2


def test_only_the_model_id_and_known_settings_reach_the_provider(gateway):
    gateway.ask(max_completion_tokens=7, seed=None, n=1)
    assert gateway.fake("alpha").requests == [
        {"model": "one", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 7}
    ]


def test_a_model_that_lacks_a_setting_is_passed_over(gateway):
    tools = [{"type": "function", "function": {"name": "f", "parameters": {}}}]
    reply = gateway.ask(tools=tools)
    assert reply.headers["x-gateway-model"] == "beta/one"
    assert gateway.fake("beta").requests[0]["tools"] == tools


@pytest.mark.parametrize(
    ("body", "param", "code"),
    [
        ({"logit_bias": {"1": 1}}, "logit_bias", "unsupported_parameter"),
        ({"made_up": True}, "made_up", "unsupported_parameter"),
        ({"n": 2}, "n", "invalid_value"),
        ({"temperature": 9}, "temperature", "invalid_value"),
        ({"temperature": "hot"}, "temperature", "invalid_value"),
        ({"max_tokens": 5000}, "max_tokens", "invalid_value"),
        ({"max_tokens": 5, "max_completion_tokens": 5}, "max_tokens", "invalid_value"),
        ({"stream_options": {"include_usage": True}}, "stream_options", "invalid_value"),
        ({"messages": []}, "messages", "invalid_value"),
        ({"messages": None}, "messages", "missing_parameter"),
        ({"messages": [{"role": "user", "content": "x", "name": "Bo"}]}, "messages.name",
         "unsupported_parameter"),
        ({"messages": [{"role": "user", "content": "x", "mood": "sad"}]}, "messages.0.mood",
         "unsupported_parameter"),
    ],
)  # fmt: skip
def test_unsupported_or_wrong_settings_are_a_clear_400(gateway, body, param, code):
    response = gateway.ask(**body)
    assert response.status_code == 400
    error = response.json()["error"]
    assert (error["param"], error["code"]) == (param, code)
    assert gateway.fake("alpha").requests == []


def test_a_combination_no_single_model_supports_is_a_400(gateway):
    tools = [{"type": "function", "function": {"name": "f", "parameters": {}}}]
    response = gateway.ask(tools=tools, user="me")
    assert response.status_code == 400
    assert response.json()["error"]["param"] == "tools"


def test_an_image_is_a_400_not_a_silent_drop(gateway):
    image = [{"type": "image_url", "image_url": {"url": "https://x.example/a.png"}}]
    response = gateway.ask(messages=[{"role": "user", "content": image}])
    assert response.status_code == 400
    assert response.json()["error"]["param"].startswith("messages.0.content")


def test_unknown_model_raises_the_sdks_not_found(gateway):
    with pytest.raises(openai.NotFoundError, match="no-such"):
        gateway.sdk.chat.completions.create(model="no-such", messages=HI)


def test_wrong_key_raises_the_sdks_authentication_error(gateway):
    gateway.key = "gw_wrong"
    with pytest.raises(openai.AuthenticationError):
        gateway.sdk.chat.completions.create(model="auto", messages=HI)


def test_body_limits(gateway):
    headers = {"Authorization": f"Bearer {gateway.key}"}
    url = f"{gateway.url}/v1/chat/completions"
    assert httpx.post(url, content=b"{nope", headers=headers).status_code == 400
    assert httpx.post(url, content=b"[]", headers=headers).status_code == 400
    assert httpx.post(url, content=b"x" * (1024 * 1024 + 1), headers=headers).status_code == 413


def test_a_providers_complaint_about_the_request_reaches_the_caller(gateway):
    bad = FakeReply(status=400, body={"error": {"message": "schema is invalid"}})
    gateway.fake("alpha").script("one", bad)
    response = gateway.ask()
    assert response.status_code == 400
    assert response.json()["error"]["message"] == "schema is invalid"


def test_failure_in_mid_stream_raises_in_the_sdk(gateway):
    gateway.fake("alpha").script("one", FakeReply(text="a b c d", error_after=2))
    text = ""
    with pytest.raises(openai.APIError, match="provider failed"):
        for chunk in gateway.sdk.chat.completions.create(model="auto", messages=HI, stream=True):
            text += chunk.choices[0].delta.content or ""
    assert text == "a b"
    call = gateway.calls()[0]
    assert (call.status, call.completion_tokens, call.usage_estimated) == ("error", 2, True)


def test_calls_are_recorded_without_their_text(gateway):
    gateway.ask(messages=[{"role": "user", "content": "my secret prompt"}])
    list(gateway.sdk.chat.completions.create(model="auto", messages=HI, stream=True))
    whole, stream = gateway.calls(2)
    assert (whole.status, whole.model, whole.stream) == ("ok", "alpha/one", False)
    # $1 and $2 per million tokens are 1000 and 2000 billionths of a dollar each.
    assert whole.cost_nusd == whole.prompt_tokens * 1000 + whole.completion_tokens * 2000 == 13000
    assert (stream.status, stream.stream, stream.usage_estimated) == ("ok", True, False)
    assert stream.first_token_ms <= stream.total_ms
    assert "secret" not in repr(whole)


def test_a_caller_who_leaves_closes_the_provider_connection(gateway):
    gateway.fake("alpha").script("one", FakeReply(text="w " * 40, per_token_s=0.03))
    stream = gateway.sdk.chat.completions.create(model="auto", messages=HI, stream=True)
    for i, _ in enumerate(stream):
        if i == 5:
            break
    stream.close()
    call = gateway.calls()[0]
    assert call.status == "disconnected"
    assert 0 < call.completion_tokens < 40
    assert gateway.fake("alpha").closed_early == 1
