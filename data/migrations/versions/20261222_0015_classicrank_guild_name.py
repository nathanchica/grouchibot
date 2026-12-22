"""Add guild_name column to classicrank_characters.

Revision ID: 0015_classicrank_guild_name
Revises: 0014_daily_levelup_posts_idx
Create Date: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015_classicrank_guild_name"
down_revision: str | Sequence[str] | None = "0014_daily_levelup_posts_idx"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes for revision 0015_classicrank_guild_name."""
    # Store the character's guild name alongside cached ClassicRank snapshots.
    op.add_column("classicrank_characters", sa.Column("guild_name", sa.String(length=64), nullable=True))
    op.create_check_constraint(
        op.f("ck_classicrank_characters_guild_name_nonempty"),
        "classicrank_characters",
        "guild_name IS NULL OR guild_name ~ '[^[:space:]]'",
    )


def downgrade() -> None:
    """Revert schema changes for revision 0015_classicrank_guild_name."""
    op.drop_constraint(
        op.f("ck_classicrank_characters_guild_name_nonempty"),
        "classicrank_characters",
        type_="check",
    )
    op.drop_column("classicrank_characters", "guild_name")
