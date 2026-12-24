"""Which models were tried for each call, and how each try ended."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("calls", sa.Column("attempts", JSONB))


def downgrade() -> None:
    op.drop_column("calls", "attempts")
