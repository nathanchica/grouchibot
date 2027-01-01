"""Add show_streaks toggle column to server_daily_levelup_configs.

Revision ID: 0019_daily_levelup_streaks
Revises: 0018_guild_applications
Create Date: 2027-01-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0019_daily_levelup_streaks"
down_revision: str | Sequence[str] | None = "0018_guild_applications"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes for revision 0019_daily_levelup_streaks."""
    op.add_column(
        "server_daily_levelup_configs",
        sa.Column("show_streaks", sa.Boolean(), server_default=sa.text("true"), nullable=False),
    )


def downgrade() -> None:
    """Revert schema changes for revision 0019_daily_levelup_streaks."""
    op.drop_column("server_daily_levelup_configs", "show_streaks")
