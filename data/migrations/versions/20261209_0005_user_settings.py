"""Add user_settings table.

Revision ID: 0005_user_settings
Revises: 0004_usage_metrics
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_user_settings"
down_revision: str | Sequence[str] | None = "0004_usage_metrics"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes for revision 0005_user_settings."""
    op.create_table(
        "user_settings",
        sa.Column("user_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("timezone", sa.String(length=64), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("user_id", name="pk_user_settings"),
        sa.CheckConstraint("user_id > 0", name=op.f("ck_user_settings_user_id_positive")),
        sa.CheckConstraint(
            "timezone IS NULL OR timezone ~ '^[A-Za-z0-9_+/-]+$'",
            name=op.f("ck_user_settings_timezone_format"),
        ),
    )


def downgrade() -> None:
    """Revert schema changes for revision 0005_user_settings."""
    op.drop_table("user_settings")
