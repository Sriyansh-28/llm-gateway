"""Settings from the environment. Production refuses to start on a weak or missing secret."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values
from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_SECRET = "dev-only-secret-change-me"  # noqa: S105 - rejected in production below
MIN_SECRET_LENGTH = 32


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    env: Literal["development", "test", "production"] = "development"
    database_url: SecretStr = SecretStr("postgresql://postgres@127.0.0.1:55432/gateway_dev")
    # Keys the HMAC that API keys are stored under, so a copied database is useless on its own.
    gateway_secret: SecretStr = SecretStr(DEFAULT_SECRET)
    # Render's free plan has no shell, so the first admin key has to come from the environment.
    gateway_admin_key: SecretStr | None = None
    gateway_config: Path = Path("config/gateway.yaml")
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    db_pool_size: int = Field(default=5, ge=1, le=50)

    @model_validator(mode="after")
    def _refuse_weak_production(self) -> Settings:
        if self.env != "production":
            return self
        problems = []
        if "database_url" not in self.model_fields_set:
            problems.append("DATABASE_URL is not set")
        secrets = {
            "GATEWAY_SECRET": self.gateway_secret,
            "GATEWAY_ADMIN_KEY": self.gateway_admin_key,
        }
        for name, secret in secrets.items():
            value = secret.get_secret_value() if secret else ""
            if not value or value == DEFAULT_SECRET:
                problems.append(f"{name} is missing or still the default")
            elif len(value) < MIN_SECRET_LENGTH:
                problems.append(f"{name} is shorter than {MIN_SECRET_LENGTH} characters")
        if problems:
            raise ValueError("refusing to start in production: " + "; ".join(problems))
        return self

    @property
    def sqlalchemy_url(self) -> str:
        """Hosts hand out postgres:// or postgresql://; SQLAlchemy needs the driver named."""
        url = self.database_url.get_secret_value()
        for prefix in ("postgresql+psycopg://", "postgresql://", "postgres://"):
            if url.startswith(prefix):
                return "postgresql+psycopg://" + url.removeprefix(prefix)
        raise ValueError("DATABASE_URL must be a Postgres URL")


def secret_from_env(name: str) -> str:
    """A provider key. The routing config names the variable, so it is not a field above."""
    return os.environ.get(name) or dotenv_values(".env").get(name) or ""
