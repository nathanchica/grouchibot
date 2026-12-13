"""Add optional 1:1 channel_id link to parties.

Revision ID: 0011_party_channel_id
Revises: 0010_user_availability_paused
Create Date: 2026-12-13
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011_party_channel_id"
down_revision: str | Sequence[str] | None = "0010_user_availability_paused"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes for revision 0011_party_channel_id."""
    op.add_column("parties", sa.Column("channel_id", sa.BigInteger(), nullable=True))
    op.create_check_constraint(
        op.f("ck_parties_channel_id_positive"),
        "parties",
        "channel_id IS NULL OR channel_id > 0",
    )
    # Allow multiple parties without a channel while keeping non-null channel links 1:1 per server.
    op.create_index(
        "uq_parties_server_channel_id",
        "parties",
        ["server_id", "channel_id"],
        unique=True,
        postgresql_where=sa.text("channel_id IS NOT NULL"),
    )


def downgrade() -> None:
    """Revert schema changes for revision 0011_party_channel_id."""
    op.drop_index("uq_parties_server_channel_id", table_name="parties")
    op.drop_constraint(op.f("ck_parties_channel_id_positive"), "parties", type_="check")
    op.drop_column("parties", "channel_id")
