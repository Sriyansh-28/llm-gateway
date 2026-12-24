"""API keys. The database holds an HMAC of each key, never the key."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import Engine, bindparam, func, select, update
from sqlalchemy.dialects.postgresql import insert

from gateway.db import api_keys

Role = Literal["admin", "caller"]
BOOTSTRAP = "bootstrap"
_ACTIVE_KEY = select(api_keys.c.id, api_keys.c.name, api_keys.c.role).where(
    api_keys.c.key_hash == bindparam("hashed"), api_keys.c.revoked_at.is_(None)
)


@dataclass(frozen=True)
class ApiKey:
    id: int
    name: str
    role: Role


@dataclass(frozen=True)
class KeyInfo:
    id: int
    name: str
    prefix: str
    role: Role
    created_at: datetime
    revoked_at: datetime | None
    daily_tokens: int | None
    daily_cost_nusd: int | None


class KeyStore:
    def __init__(self, engine: Engine, secret: str) -> None:
        self._engine = engine
        self._secret = secret.encode()

    def _hash(self, key: str) -> str:
        # The keys are 256 random bits, so a slow password hash would add delay and no safety.
        return hmac.new(self._secret, key.encode(), hashlib.sha256).hexdigest()

    def create(
        self,
        name: str,
        role: Role,
        daily_tokens: int | None = None,
        daily_cost_nusd: int | None = None,
    ) -> tuple[int, str]:
        """Returns the key itself. This is the only time anyone sees it."""
        key = "gw_" + secrets.token_urlsafe(32)
        values = {
            "name": name,
            "prefix": key[:8],
            "key_hash": self._hash(key),
            "role": role,
            "daily_tokens": daily_tokens,
            "daily_cost_nusd": daily_cost_nusd,
        }
        with self._engine.begin() as conn:
            key_id = conn.execute(insert(api_keys).values(values).returning(api_keys.c.id))
            return key_id.scalar_one(), key

    def find(self, key: str) -> ApiKey | None:
        with self._engine.connect() as conn:
            row = conn.execute(_ACTIVE_KEY, {"hashed": self._hash(key)}).one_or_none()
        return ApiKey(row.id, row.name, row.role) if row else None

    def list(self) -> list[KeyInfo]:
        columns = [api_keys.c[name] for name in KeyInfo.__dataclass_fields__]
        with self._engine.connect() as conn:
            return [KeyInfo(*row) for row in conn.execute(select(*columns).order_by(api_keys.c.id))]

    def revoke(self, key_id: int) -> bool:
        query = (
            update(api_keys)
            .where(api_keys.c.id == key_id, api_keys.c.revoked_at.is_(None))
            .values(revoked_at=func.now())
        )
        with self._engine.begin() as conn:
            return conn.execute(query).rowcount == 1

    def sync_bootstrap_admin(self, key: str) -> None:
        """Make the environment's admin key the only bootstrap key, so changing it revokes it."""
        hashed = self._hash(key)
        values = {"name": BOOTSTRAP, "prefix": "env", "key_hash": hashed, "role": "admin"}
        with self._engine.begin() as conn:
            conn.execute(
                update(api_keys)
                .where(
                    api_keys.c.name == BOOTSTRAP,
                    api_keys.c.key_hash != hashed,
                    api_keys.c.revoked_at.is_(None),
                )
                .values(revoked_at=func.now())
            )
            conn.execute(
                insert(api_keys)
                .values(values)
                .on_conflict_do_update(
                    index_elements=[api_keys.c.key_hash], set_={"revoked_at": None}
                )
            )
