import pytest
from pydantic import ValidationError

from gateway.settings import DEFAULT_SECRET, Settings

GOOD = {
    "env": "production",
    "database_url": "postgresql://u:p@db.example/gateway",
    "gateway_secret": "s" * 32,
    "gateway_admin_key": "a" * 32,
}


@pytest.fixture(autouse=True)
def _no_ambient_env(monkeypatch):
    for name in ("ENV", "DATABASE_URL", "GATEWAY_SECRET", "GATEWAY_ADMIN_KEY"):
        monkeypatch.delenv(name, raising=False)


def test_production_starts_with_real_secrets():
    assert Settings(_env_file=None, **GOOD).env == "production"


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("gateway_secret", None, "GATEWAY_SECRET is missing"),
        ("gateway_secret", DEFAULT_SECRET, "GATEWAY_SECRET is missing or still the default"),
        ("gateway_secret", "short", "GATEWAY_SECRET is shorter"),
        ("gateway_admin_key", None, "GATEWAY_ADMIN_KEY is missing"),
        ("gateway_admin_key", "short", "GATEWAY_ADMIN_KEY is shorter"),
        ("database_url", None, "DATABASE_URL is not set"),
    ],
)
def test_production_refuses_missing_or_weak_secrets(field, value, message):
    values = {k: v for k, v in GOOD.items() if k != field}
    if value is not None:
        values[field] = value
    with pytest.raises(ValidationError, match=message):
        Settings(_env_file=None, **values)


@pytest.mark.parametrize("prefix", ["postgres://", "postgresql://", "postgresql+psycopg://"])
def test_any_postgres_url_gets_the_right_driver(prefix):
    settings = Settings(_env_file=None, database_url=prefix + "u@h/d")
    assert settings.sqlalchemy_url == "postgresql+psycopg://u@h/d"


def test_other_databases_are_refused():
    with pytest.raises(ValueError, match="must be a Postgres URL"):
        _ = Settings(_env_file=None, database_url="sqlite:///x.db").sqlalchemy_url
