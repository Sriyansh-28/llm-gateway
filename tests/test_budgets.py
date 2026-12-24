"""Token and cost limits per key: reserve the worst case, then correct it."""

import os
import socket
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from conftest import TEST_CONFIG, TEST_SECRET
from sqlalchemy import select, text

from gateway import db
from gateway.config import FakeReply
from gateway.ledger import BudgetRefused, Ledger, Outcome

HI = [{"role": "user", "content": "hi"}]


def limited(gateway, keys, **limits):
    gateway.key = keys.create("limited", "caller", **limits)[1]
    return gateway


def used(engine) -> tuple[int, int]:
    with engine.connect() as conn:
        row = conn.execute(select(db.budget_days)).one()
    return row.used_tokens, row.used_cost_nusd


def reserve(gateway) -> int:
    """How many tokens one `ask` reserves."""
    gateway.ask()
    return gateway.calls()[0].reserved_tokens


def test_a_caller_who_leaves_before_the_first_event_still_pays_for_it(gateway):
    gateway.fake("alpha").script(
        "one", FakeReply(text="w " * 40, first_token_s=0.3, per_token_s=0.02)
    )
    with socket.create_connection(("127.0.0.1", int(gateway.url.rsplit(":", 1)[1]))) as sock:
        body = b'{"model":"auto","stream":true,"messages":[{"role":"user","content":"hi"}]}'
        head = (
            f"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {gateway.key}"
        )
        sock.sendall(f"{head}\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
        deadline = time.monotonic() + 5
        while not gateway.fake("alpha").requests:  # leave only once the provider has been asked
            assert time.monotonic() < deadline
            time.sleep(0.01)
    call = gateway.calls()[0]
    assert call.status == "disconnected"
    assert call.completion_tokens >= 1


def test_usage_replaces_the_reservation(gateway):
    gateway.ask()
    call = gateway.calls()[0]
    assert call.reserved_tokens > 50 + call.prompt_tokens  # 50 is the output limit
    assert used(gateway.engine) == (6, 1 * 1000 + 5 * 2000)


def test_a_failed_call_costs_nothing(gateway):
    gateway.fake("alpha").script("one", FakeReply(status=400))
    gateway.ask()
    gateway.calls()
    assert used(gateway.engine) == (0, 0)


def test_a_caller_who_leaves_half_way_pays_for_what_was_generated(gateway):
    gateway.fake("alpha").script("one", FakeReply(text="w " * 40, per_token_s=0.03))
    stream = gateway.sdk.chat.completions.create(model="auto", messages=HI, stream=True)
    for i, _ in enumerate(stream):
        if i == 10:
            break
    stream.close()
    call = gateway.calls()[0]
    assert (call.status, call.usage_estimated) == ("disconnected", True)
    assert 10 <= call.completion_tokens < 40
    assert used(gateway.engine)[0] == call.prompt_tokens + call.completion_tokens


@pytest.mark.parametrize("limits", [{"daily_tokens": 60}, {"daily_cost_nusd": 60_000}])
def test_a_call_that_could_pass_the_limit_is_refused_before_it_is_made(gateway, keys, limits):
    response = limited(gateway, keys, **limits).ask()
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "insufficient_quota"
    assert response.headers["x-should-retry"] == "false"
    assert gateway.fake("alpha").requests == []
    assert gateway.calls()[0].status == "refused"


def test_a_smaller_output_limit_reserves_less(gateway, keys):
    need = reserve(gateway)
    limited(gateway, keys, daily_tokens=need - 1)
    assert gateway.ask().status_code == 429
    assert gateway.ask(max_tokens=49).status_code == 200


def test_the_reservation_covers_the_dearest_fallback(gateway, keys, config):
    prices = {"beta/one": config.models["beta/one"].price.model_copy(update={"output": 100.0})}
    models = {
        name: m.model_copy(update={"price": prices.get(name, m.price)})
        for name, m in config.models.items()
    }
    gateway.app.state.gateway.config = config.model_copy(update={"models": models})
    gateway.ask()
    assert gateway.calls()[0].reserved_cost_nusd > 50 * 100_000


def test_yesterdays_use_does_not_count(gateway, keys, engine):
    need = reserve(gateway)
    limited(gateway, keys, daily_tokens=need)
    assert gateway.ask().status_code == 200
    assert gateway.ask().status_code == 429
    with engine.begin() as conn:
        conn.execute(text("UPDATE budget_days SET day = day - 1"))
    assert gateway.ask().status_code == 200


def test_fifty_calls_at_once_cannot_pass_the_limit(gateway, keys):
    need = reserve(gateway)
    limited(gateway, keys, daily_tokens=5 * need)
    # Long enough that no call ends, and frees what it held, before all 50 have asked.
    config = gateway.app.state.gateway.config
    patient = config.timeouts.model_copy(update={"total_s": 20, "request_s": 20})
    gateway.app.state.gateway.config = config.model_copy(update={"timeouts": patient})
    gateway.fake("alpha").script("one", *[FakeReply(first_token_s=5)] * 50)
    start = threading.Barrier(50)
    headers = {"Authorization": f"Bearer {gateway.key}"}
    limits = httpx.Limits(max_connections=50)
    with httpx.Client(headers=headers, timeout=30, limits=limits) as client:

        def one(_) -> int:
            start.wait()
            body = {"model": "auto", "messages": HI}
            return client.post(f"{gateway.url}/v1/chat/completions", json=body).status_code

        with ThreadPoolExecutor(50) as pool:
            codes = Counter(pool.map(one, range(50)))
    assert codes == {200: 5, 429: 45}
    assert len(gateway.fake("alpha").requests) == 1 + 5  # the first one measured `need`
    refused = [c for c in gateway.calls(51) if c.status == "refused"]
    # The budget is held, not spent, so a retry can work. The SDK may retry this one by itself.
    assert {c.error_code for c in refused} == {"budget_held"}


def test_the_lock_holds_when_calls_reserve_at_the_same_instant(engine, keys):
    key_id, _ = keys.create("k", "caller", daily_tokens=1000)
    ledger, start = Ledger(engine), threading.Barrier(50)

    def one(_) -> bool:
        start.wait()
        try:
            ledger.open(
                request_id="r", key_id=key_id, asked_for="auto", stream=False, data_class="private",
                tokens=100, cost_nusd=0, ttl_s=60,
            )  # fmt: skip
        except BudgetRefused:
            return False
        return True

    with ThreadPoolExecutor(50) as pool:
        assert sum(pool.map(one, range(50))) == 10


def test_closing_twice_charges_once(engine, keys):
    key_id, _ = keys.create("k", "caller")
    ledger = Ledger(engine)
    call = ledger.open(
        request_id="r",
        key_id=key_id,
        asked_for="auto",
        stream=False,
        data_class="private",
        tokens=9,
        cost_nusd=9,
        ttl_s=9,
    )
    for _ in range(2):
        ledger.close(call, Outcome(status="ok", prompt_tokens=3, completion_tokens=4, cost_nusd=5))
    assert used(engine) == (7, 5)


def test_killing_the_server_does_not_hold_the_budget_forever(gateway, keys, database_url, tmp_path):
    need = reserve(gateway)
    limited(gateway, keys, daily_tokens=need)
    slow = TEST_CONFIG.replace("alpha says hello to you", "w " * 45).replace(
        'fake: { text: "w', 'fake: { per_token_s: 0.02, text: "w', 1
    )
    (tmp_path / "gateway.yaml").write_text(slow, encoding="utf-8")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {
        **os.environ,
        "ENV": "test",
        "DATABASE_URL": database_url,
        "GATEWAY_SECRET": TEST_SECRET,
        "GATEWAY_CONFIG": str(tmp_path / "gateway.yaml"),
    }
    # On Windows a venv's python.exe starts the real one, which would survive the kill.
    env["PYTHONPATH"] = os.pathsep.join(sys.path)
    command = [sys._base_executable, "-m", "uvicorn", "gateway.main:create_app", "--factory"]
    root = Path(__file__).resolve().parent.parent
    server = subprocess.Popen([*command, "--port", str(port)], env=env, cwd=root, stdout=-3)
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                httpx.get(f"{url}/healthz")
                break
            except httpx.HTTPError:
                time.sleep(0.2)
        body = {"model": "auto", "messages": HI, "stream": True}
        headers = {"Authorization": f"Bearer {gateway.key}"}
        with httpx.stream(
            "POST", f"{url}/v1/chat/completions", json=body, headers=headers, timeout=10
        ) as response:
            assert response.status_code == 200
            next(response.iter_lines())
            server.kill()
            server.wait()
            # The gateway fixture shares the database, so it stands in for the restarted server.
            held = gateway.ask()
            assert (held.status_code, held.json()["error"]["code"]) == (429, "budget_held")
    finally:
        server.kill()
        server.wait()
    deadline = time.monotonic() + 10
    while (response := gateway.ask()).status_code != 200:
        assert time.monotonic() < deadline, "the reservation never expired"
        time.sleep(0.25)


def test_an_estimated_prompt_includes_the_tools(gateway):
    silent = FakeReply(report_usage=False)
    gateway.fake("beta").script("one", silent, silent)
    tool = {"type": "function", "function": {"name": "f", "description": "x" * 4000}}
    gateway.ask("beta/one")
    gateway.ask("beta/one", tools=[tool])
    plain, with_tools = gateway.calls(2)
    assert with_tools.usage_estimated
    assert with_tools.prompt_tokens - plain.prompt_tokens >= 1000
