"""Tables and the engine.

Queries run on a normal (blocking) engine in worker threads. Async psycopg cannot use Windows'
default event loop, and at this size a handful of threads is not the bottleneck.
"""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Engine,
    ForeignKey,
    Identity,
    Index,
    Integer,
    MetaData,
    Table,
    Text,
    Uuid,
    create_engine,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

metadata = MetaData(
    naming_convention={
        "ix": "ix_%(table_name)s_%(column_0_name)s",
        "uq": "uq_%(table_name)s_%(column_0_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s",
        "pk": "pk_%(table_name)s",
    }
)

api_keys = Table(
    "api_keys",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("name", Text, nullable=False),
    Column("prefix", Text, nullable=False),
    Column("key_hash", Text, nullable=False, unique=True),
    Column("role", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("revoked_at", DateTime(timezone=True)),
    Column("daily_tokens", BigInteger),  # no limit if empty
    Column("daily_cost_nusd", BigInteger),
    CheckConstraint("role IN ('admin', 'caller')", name="role"),
)

# What a key has used on one UTC day. Calls on the same key take turns by locking this row.
budget_days = Table(
    "budget_days",
    metadata,
    Column("key_id", BigInteger, ForeignKey("api_keys.id"), primary_key=True),
    Column("day", Date, primary_key=True),
    Column("used_tokens", BigInteger, nullable=False),
    Column("used_cost_nusd", BigInteger, nullable=False),
)

# One row per call that passed the key check and validation. It never holds prompt or reply text.
calls = Table(
    "calls",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("request_id", Text, nullable=False),
    Column("key_id", BigInteger, ForeignKey("api_keys.id"), nullable=False),
    Column("asked_for", Text, nullable=False),  # the route or model the caller named
    Column("stream", Boolean, nullable=False),
    Column("data_class", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("error_code", Text),
    Column("day", Date, nullable=False),
    Column("reserved_tokens", BigInteger, nullable=False),
    Column("reserved_cost_nusd", BigInteger, nullable=False),
    Column("expires_at", DateTime(timezone=True)),
    Column("model", Text),  # the model that answered
    Column("prompt_tokens", BigInteger),
    Column("completion_tokens", BigInteger),
    Column("cost_nusd", BigInteger),  # billionths of a dollar, at list price
    Column("usage_estimated", Boolean),  # true when the provider reported no token counts
    Column("attempts", JSONB),  # [{"model", "result", "ms"}], one per try
    Column("first_token_ms", Integer),
    Column("total_ms", Integer),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("finished_at", DateTime(timezone=True)),
    CheckConstraint("status IN ('open', 'ok', 'error', 'disconnected', 'refused')", name="status"),
    CheckConstraint("data_class IN ('private', 'public')", name="data_class"),
    Index("ix_calls_open", "key_id", "day", postgresql_where=text("status = 'open'")),
    Index("ix_calls_key_id_created_at", "key_id", "created_at"),
)


def make_engine(url: str, pool_size: int = 5) -> Engine:
    # Neon suspends an idle database and drops its connections, hence pre_ping.
    return create_engine(
        url,
        pool_size=pool_size,
        max_overflow=pool_size,
        pool_pre_ping=True,
        pool_recycle=300,
        connect_args={"connect_timeout": 10},
    )


def ping(engine: Engine) -> None:
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
