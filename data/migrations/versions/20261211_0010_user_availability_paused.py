"""Add is_paused column to user_availability_profiles.

Revision ID: 0010_user_availability_paused
Revises: 0009_user_availability
Create Date: 2026-12-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010_user_availability_paused"
down_revision: str | Sequence[str] | None = "0009_user_availability"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes for revision 0010_user_availability_paused."""
    op.add_column(
        "user_availability_profiles",
        sa.Column("is_paused", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )


def downgrade() -> None:
    """Revert schema changes for revision 0010_user_availability_paused."""
    op.drop_column("user_availability_profiles", "is_paused")
