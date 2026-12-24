"""Whether each call was private or public."""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "calls", sa.Column("data_class", sa.Text, nullable=False, server_default="private")
    )
    op.alter_column("calls", "data_class", server_default=None)
    op.create_check_constraint(
        op.f("ck_calls_data_class"), "calls", "data_class IN ('private', 'public')"
    )


def downgrade() -> None:
    op.drop_column("calls", "data_class")
