"""Every database test runs on real Postgres.

TEST_DATABASE_URL if it is set (CI), otherwise the bundled server from scripts/pg.py. The schema is
wiped at the start, so the database name has to end in _test.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import uvicorn
from alembic import command
from alembic.config import Config as AlembicConfig
from openai import OpenAI
from sqlalchemy import Engine, make_url, select, text

from gateway import db
from gateway.auth import KeyStore
from gateway.config import Config, parse_config
from gateway.main import create_app
from gateway.providers.fake import FakeTransport
from gateway.settings import Settings

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

TEST_SECRET = "test-secret-" + "x" * 32


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    url = os.environ.get("TEST_DATABASE_URL")
    started = False
    if not url:
        import pg

        started = pg.start()
        # Not waiting for the disk is fine for data that is wiped every run, and much faster.
        fast = "?options=-csynchronous_commit%3Doff"
        url = f"postgresql://postgres@127.0.0.1:{pg.PORT}/gateway_test{fast}"
    if not (make_url(url).database or "").endswith("_test"):
        pytest.exit("Refusing to run: the tests wipe the database, so its name must end in _test")
    yield url
    if started:
        pg.stop()


@pytest.fixture(scope="session")
def alembic_config(database_url: str) -> AlembicConfig:
    config = AlembicConfig(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.attributes["url"] = Settings(_env_file=None, database_url=database_url).sqlalchemy_url
    return config


@pytest.fixture(scope="session")
def _migrated(alembic_config: AlembicConfig) -> Iterator[Engine]:
    engine = db.make_engine(alembic_config.attributes["url"])
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
    command.upgrade(alembic_config, "head")
    yield engine
    engine.dispose()


@pytest.fixture
def engine(_migrated: Engine) -> Engine:
    """A migrated, empty database."""
    names = ", ".join(table.name for table in db.metadata.sorted_tables)
    with _migrated.begin() as conn:
        conn.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))
    return _migrated


@pytest.fixture
def settings(database_url: str) -> Settings:
    return Settings(
        _env_file=None, env="test", database_url=database_url, gateway_secret=TEST_SECRET
    )


# Two fake providers that behave like real ones. "alpha" is tried first.
TEST_CONFIG = """
default_max_tokens: 50
timeouts:
  { connect_s: 0.2, first_token_s: 0.4, total_s: 1, request_s: 2.5, reservation_margin_s: 1 }
retries: { backoff_s: 0.01, max_wait_s: 1, breaker_failures: 3, breaker_cooldown_s: 0.5 }
providers:
  alpha: { kind: fake }
  beta: { kind: fake, limits_shared_by: provider }
models:
  alpha/one: &model
    provider: alpha
    id: one
    context: 8192
    max_output: 1000
    price: { input: 1, output: 2 }
    supports: [temperature, seed, response_format, user]
    fake: { text: "alpha says hello to you" }
  alpha/two: { <<: *model, id: two, fake: { text: "alpha two says hello" } }
  beta/one:
    <<: *model
    provider: beta
    supports: [temperature, seed, response_format, tools]
    fake: { text: "beta says hello to you" }
routes:
  auto:
    - models: [alpha/one, beta/one]
  same-provider:
    - models: [alpha/one, alpha/two]
"""


@dataclass
class Running:
    """A gateway on a real port, called through the official OpenAI SDK."""

    url: str
    key: str
    engine: Engine
    app: object

    @property
    def sdk(self) -> OpenAI:
        # Only the base URL and the key differ from calling OpenAI.
        return OpenAI(base_url=f"{self.url}/v1", api_key=self.key, max_retries=0)

    def post(self, body: dict, **kwargs) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self.key}", **kwargs.pop("headers", {})}
        return httpx.post(
            f"{self.url}/v1/chat/completions", json=body, headers=headers, timeout=10, **kwargs
        )

    def ask(self, model: str = "auto", headers: dict | None = None, **extra) -> httpx.Response:
        body = {"model": model, "messages": [{"role": "user", "content": "hi"}], **extra}
        return self.post(body, headers=headers or {})

    def fake(self, provider: str) -> FakeTransport:
        return self.app.state.gateway.providers[provider].transport

    def calls(self, count: int = 1) -> list:
        """The recorded calls, once `count` of them are closed."""
        deadline = time.monotonic() + 5
        while True:
            with self.engine.connect() as conn:
                rows = conn.execute(select(db.calls).order_by(db.calls.c.created_at)).all()
            if len([r for r in rows if r.status != "open"]) >= count:
                return rows
            assert time.monotonic() < deadline, f"calls not closed: {rows}"
            time.sleep(0.02)


@pytest.fixture
def config() -> Config:
    return parse_config(TEST_CONFIG)


@pytest.fixture
def keys(engine: Engine) -> KeyStore:
    return KeyStore(engine, TEST_SECRET)


@pytest.fixture
def gateway(engine: Engine, settings: Settings, config: Config, keys: KeyStore) -> Iterator:
    app = create_app(settings, config)
    server = uvicorn.Server(uvicorn.Config(app, port=0, log_config=None, lifespan="on"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        assert thread.is_alive(), "the server did not start"
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield Running(f"http://127.0.0.1:{port}", keys.create("test", "caller")[1], engine, app)
    server.should_exit = True
    thread.join(timeout=10)
    assert not thread.is_alive(), "the server did not stop"
