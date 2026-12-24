import json
import logging

import httpx
import pytest

from gateway.logs import JsonFormatter, request_id_var
from gateway.main import create_app
from gateway.settings import Settings


def client_for(settings: Settings, *, raise_app_exceptions: bool = True) -> httpx.AsyncClient:
    app = create_app(settings)

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("secret detail")

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=raise_app_exceptions)
    return httpx.AsyncClient(transport=transport, base_url="http://gateway")


async def test_health_works_without_a_database():
    dead = Settings(_env_file=None, database_url="postgresql://x@127.0.0.1:1/none_test")
    async with client_for(dead) as client:
        assert (await client.get("/healthz")).status_code == 200
        response = await client.get("/readyz")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "database_unavailable"


async def test_ready_with_a_database(engine, settings):
    async with client_for(settings) as client:
        assert (await client.get("/readyz")).json() == {"status": "ready"}


async def test_unknown_path_uses_openai_error_format(settings):
    async with client_for(settings) as client:
        response = await client.get("/nope")
    assert response.status_code == 404
    assert set(response.json()["error"]) == {"message", "type", "param", "code"}


async def test_a_crash_returns_a_plain_500_without_details(settings):
    async with client_for(settings, raise_app_exceptions=False) as client:
        response = await client.get("/boom")
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert "secret detail" not in response.text


@pytest.mark.parametrize(
    ("sent", "kept"), [("abc-12345678", True), ("bad\tid", False), ("x", False)]
)
async def test_request_id_is_echoed_only_when_safe(settings, sent, kept):
    async with client_for(settings) as client:
        returned = (await client.get("/healthz", headers={"X-Request-ID": sent})).headers[
            "x-request-id"
        ]
    assert (returned == sent) is kept
    assert len(returned) >= 8


def test_logs_are_json_with_the_request_id():
    token = request_id_var.set("req-12345678")
    try:
        record = logging.LogRecord("gateway", logging.INFO, "f", 1, "hello %s", ("you",), None)
        record.fields = {"status": 200}
        entry = json.loads(JsonFormatter().format(record))
    finally:
        request_id_var.reset(token)
    assert entry["msg"] == "hello you"
    assert entry["request_id"] == "req-12345678"
    assert entry["status"] == 200
