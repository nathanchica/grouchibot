"""Add day-leading index on daily_levelup_posts for daily post-log lookups.

Revision ID: 0014_daily_levelup_posts_idx
Revises: 0013_daily_levelup_and_history
Create Date: 2026-12-15
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0014_daily_levelup_posts_idx"
down_revision: str | Sequence[str] | None = "0013_daily_levelup_and_history"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes for revision 0014_daily_levelup_posts_idx."""
    # Allow per-day post checks filtering only on utc_day to avoid full-table scans.
    op.create_index(
        "ix_daily_levelup_posts_day_server",
        "daily_levelup_posts",
        ["utc_day", "server_id"],
        unique=False,
    )


def downgrade() -> None:
    """Revert schema changes for revision 0014_daily_levelup_posts_idx."""
    op.drop_index("ix_daily_levelup_posts_day_server", table_name="daily_levelup_posts")
