"""Daily limits per key, what each key used per day, and what its open calls have reserved."""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

STATUSES = "status IN ('open', 'ok', 'error', 'disconnected'{})"


def upgrade() -> None:
    op.add_column("api_keys", sa.Column("daily_tokens", sa.BigInteger))
    op.add_column("api_keys", sa.Column("daily_cost_nusd", sa.BigInteger))
    op.create_table(
        "budget_days",
        sa.Column("key_id", sa.BigInteger, sa.ForeignKey("api_keys.id"), primary_key=True),
        sa.Column("day", sa.Date, primary_key=True),
        sa.Column("used_tokens", sa.BigInteger, nullable=False),
        sa.Column("used_cost_nusd", sa.BigInteger, nullable=False),
    )
    for name in ("reserved_tokens", "reserved_cost_nusd"):
        op.add_column("calls", sa.Column(name, sa.BigInteger, nullable=False, server_default="0"))
        op.alter_column("calls", name, server_default=None)
    op.add_column(
        "calls",
        sa.Column("day", sa.Date, nullable=False, server_default=sa.text("CURRENT_DATE")),
    )
    op.alter_column("calls", "day", server_default=None)
    op.add_column("calls", sa.Column("expires_at", sa.DateTime(timezone=True)))
    op.create_index(
        "ix_calls_open", "calls", ["key_id", "day"], postgresql_where=sa.text("status = 'open'")
    )
    op.drop_constraint(op.f("ck_calls_status"), "calls")
    op.create_check_constraint(op.f("ck_calls_status"), "calls", STATUSES.format(", 'refused'"))


def downgrade() -> None:
    op.execute("DELETE FROM calls WHERE status = 'refused'")
    op.drop_constraint(op.f("ck_calls_status"), "calls")
    op.create_check_constraint(op.f("ck_calls_status"), "calls", STATUSES.format(""))
    op.drop_index("ix_calls_open", "calls")
    for name in ("expires_at", "day", "reserved_cost_nusd", "reserved_tokens"):
        op.drop_column("calls", name)
    op.drop_table("budget_days")
    op.drop_column("api_keys", "daily_cost_nusd")
    op.drop_column("api_keys", "daily_tokens")
