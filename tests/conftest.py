"""Every database test runs on real Postgres.

TEST_DATABASE_URL if it is set (CI), otherwise the bundled server from scripts/pg.py. The schema is
wiped at the start, so the database name has to end in _test.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, make_url, text

from gateway import db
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
def alembic_config(database_url: str) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.attributes["url"] = Settings(_env_file=None, database_url=database_url).sqlalchemy_url
    return config


@pytest.fixture(scope="session")
def _migrated(alembic_config: Config) -> Iterator[Engine]:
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
