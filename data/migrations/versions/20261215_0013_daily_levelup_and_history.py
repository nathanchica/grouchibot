"""Add daily level-up config tables, character daily history, and post log.

Revision ID: 0013_daily_levelup_and_history
Revises: 0012_add_rotation_system
Create Date: 2026-12-15
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013_daily_levelup_and_history"
down_revision: str | Sequence[str] | None = "0012_add_rotation_system"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes for revision 0013_daily_levelup_and_history."""
    # Dedicated daily level-up config tables stay isolated from server_configs resets.
    op.create_table(
        "server_daily_levelup_configs",
        sa.Column("server_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("channel_id", sa.BigInteger(), nullable=True),
        sa.Column("message", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("server_id", name="pk_server_daily_levelup_configs"),
        sa.CheckConstraint(
            "server_id > 0",
            name=op.f("ck_server_daily_levelup_configs_server_id_positive"),
        ),
        sa.CheckConstraint(
            "channel_id IS NULL OR channel_id > 0",
            name=op.f("ck_server_daily_levelup_configs_channel_id_positive"),
        ),
        sa.CheckConstraint(
            "message IS NULL OR (message ~ '[^[:space:]]' AND char_length(message) <= 500)",
            name=op.f("ck_server_daily_levelup_configs_message_valid"),
        ),
    )

    op.create_table(
        "server_daily_levelup_roles",
        sa.Column("server_id", sa.BigInteger(), nullable=False),
        sa.Column("role_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("sort_order", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["server_id"],
            ["server_daily_levelup_configs.server_id"],
            name="fk_server_daily_levelup_roles_server_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("server_id", "role_id", name="pk_server_daily_levelup_roles"),
        sa.CheckConstraint(
            "role_id > 0",
            name=op.f("ck_server_daily_levelup_roles_role_id_positive"),
        ),
    )
    op.create_index(
        "ix_server_daily_levelup_roles_server_order",
        "server_daily_levelup_roles",
        ["server_id", "sort_order", "role_id"],
        unique=False,
    )

    # Persist daily UTC snapshots per character for level-up diffs and future growth charts.
    op.create_table(
        "classicrank_character_daily_history",
        sa.Column("world", sa.String(length=32, collation="C"), nullable=False),
        sa.Column("normalized_name", sa.String(length=75, collation="C"), nullable=False),
        sa.Column("utc_day", sa.Date(), nullable=False),
        sa.Column("level", sa.BigInteger(), nullable=False),
        sa.Column("fame", sa.BigInteger(), nullable=False),
        sa.Column("overall_rank", sa.BigInteger(), nullable=True),
        sa.Column("recorded_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("world", "normalized_name", "utc_day", name="pk_classicrank_character_daily_history"),
        sa.CheckConstraint(
            "world ~ '^[a-z0-9_-]+$'",
            name=op.f("ck_classicrank_character_daily_history_world_format"),
        ),
        sa.CheckConstraint(
            "normalized_name ~ '[^[:space:]]'",
            name=op.f("ck_classicrank_character_daily_history_normalized_name_nonempty"),
        ),
        sa.CheckConstraint(
            "level >= 0",
            name=op.f("ck_classicrank_character_daily_history_level_nonnegative"),
        ),
        sa.CheckConstraint(
            "overall_rank IS NULL OR overall_rank > 0",
            name=op.f("ck_classicrank_character_daily_history_overall_rank_positive"),
        ),
    )
    op.create_index(
        "ix_classicrank_daily_history_lookup",
        "classicrank_character_daily_history",
        ["world", "normalized_name", sa.literal_column("utc_day DESC")],
        unique=False,
    )

    # Track per-server daily reset posts independently for grace-window idempotency.
    op.create_table(
        "daily_levelup_posts",
        sa.Column("server_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("utc_day", sa.Date(), nullable=False),
        sa.Column("levelup_count", sa.BigInteger(), nullable=False),
        sa.Column("posted_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("server_id", "utc_day", name="pk_daily_levelup_posts"),
        sa.CheckConstraint(
            "server_id > 0",
            name=op.f("ck_daily_levelup_posts_server_id_positive"),
        ),
        sa.CheckConstraint(
            "levelup_count >= 0",
            name=op.f("ck_daily_levelup_posts_levelup_count_nonnegative"),
        ),
    )


def downgrade() -> None:
    """Revert schema changes for revision 0013_daily_levelup_and_history."""
    op.drop_table("daily_levelup_posts")
    op.drop_index("ix_classicrank_daily_history_lookup", table_name="classicrank_character_daily_history")
    op.drop_table("classicrank_character_daily_history")
    op.drop_index("ix_server_daily_levelup_roles_server_order", table_name="server_daily_levelup_roles")
    op.drop_table("server_daily_levelup_roles")
    op.drop_table("server_daily_levelup_configs")
