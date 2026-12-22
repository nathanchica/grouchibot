"""Add guild roster watch config tables, ClassicRank guild metadata, roster members, and snapshots.

Revision ID: 0016_guild_roster_watch
Revises: 0015_classicrank_guild_name
Create Date: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0016_guild_roster_watch"
down_revision: str | Sequence[str] | None = "0015_classicrank_guild_name"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes for revision 0016_guild_roster_watch."""
    # Store latest full guild metadata from ClassicRank for departure tracking and future guild roster views.
    op.create_table(
        "classicrank_guilds",
        sa.Column("world", sa.String(length=32, collation="C"), nullable=False),
        sa.Column("normalized_name", sa.String(length=192, collation="C"), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("display_name", sa.String(length=64), nullable=True),
        sa.Column("classicrank_id", sa.BigInteger(), nullable=True),
        sa.Column("game_guild_id", sa.BigInteger(), nullable=True),
        sa.Column("emblem_image_url", sa.Text(), nullable=True),
        sa.Column(
            "guild_masters",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("guild_type", sa.String(length=64), nullable=True),
        sa.Column("claimed", sa.Boolean(), nullable=True),
        sa.Column("verified", sa.Boolean(), nullable=True),
        sa.Column("capacity", sa.BigInteger(), nullable=True),
        sa.Column("members", sa.BigInteger(), nullable=False),
        sa.Column("active_7d", sa.BigInteger(), nullable=True),
        sa.Column("total_level", sa.BigInteger(), nullable=True),
        sa.Column("average_level", sa.Double(), nullable=True),
        sa.Column("top15_average_level", sa.Double(), nullable=True),
        sa.Column("levels_7d", sa.BigInteger(), nullable=True),
        sa.Column("guild_power_score", sa.Double(), nullable=True),
        sa.Column("guild_power_rank", sa.BigInteger(), nullable=True),
        sa.Column("guild_power_world_rank", sa.BigInteger(), nullable=True),
        sa.Column("guild_power_rank_yesterday", sa.BigInteger(), nullable=True),
        sa.Column("url", sa.Text(), nullable=True),
        sa.Column("source_updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("fetched_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("world", "normalized_name", name="pk_classicrank_guilds"),
        sa.CheckConstraint("world ~ '^[a-z0-9_-]+$'", name=op.f("ck_classicrank_guilds_world_format")),
        sa.CheckConstraint(
            "normalized_name ~ '[^[:space:]]'",
            name=op.f("ck_classicrank_guilds_normalized_name_nonempty"),
        ),
        sa.CheckConstraint("name ~ '[^[:space:]]'", name=op.f("ck_classicrank_guilds_name_nonempty")),
        sa.CheckConstraint(
            "display_name IS NULL OR display_name ~ '[^[:space:]]'",
            name=op.f("ck_classicrank_guilds_display_name_nonempty"),
        ),
        sa.CheckConstraint(
            "classicrank_id IS NULL OR classicrank_id > 0",
            name=op.f("ck_classicrank_guilds_classicrank_id_positive"),
        ),
        sa.CheckConstraint(
            "game_guild_id IS NULL OR game_guild_id > 0",
            name=op.f("ck_classicrank_guilds_game_guild_id_positive"),
        ),
        sa.CheckConstraint(
            "emblem_image_url IS NULL OR emblem_image_url ~ '[^[:space:]]'",
            name=op.f("ck_classicrank_guilds_emblem_image_url_nonempty"),
        ),
        sa.CheckConstraint(
            "guild_type IS NULL OR guild_type ~ '[^[:space:]]'",
            name=op.f("ck_classicrank_guilds_guild_type_nonempty"),
        ),
        sa.CheckConstraint(
            "capacity IS NULL OR capacity >= 0",
            name=op.f("ck_classicrank_guilds_capacity_nonnegative"),
        ),
        sa.CheckConstraint("members >= 0", name=op.f("ck_classicrank_guilds_members_nonnegative")),
        sa.CheckConstraint(
            "active_7d IS NULL OR active_7d >= 0",
            name=op.f("ck_classicrank_guilds_active_7d_nonnegative"),
        ),
        sa.CheckConstraint(
            "total_level IS NULL OR total_level >= 0",
            name=op.f("ck_classicrank_guilds_total_level_nonnegative"),
        ),
        sa.CheckConstraint(
            "average_level IS NULL OR (average_level >= 0 AND average_level < 'Infinity'::double precision)",
            name=op.f("ck_classicrank_guilds_avg_level_nonnegative"),
        ),
        sa.CheckConstraint(
            "top15_average_level IS NULL OR "
            "(top15_average_level >= 0 AND top15_average_level < 'Infinity'::double precision)",
            name=op.f("ck_classicrank_guilds_top15_avg_level_nonneg"),
        ),
        sa.CheckConstraint(
            "levels_7d IS NULL OR levels_7d >= 0",
            name=op.f("ck_classicrank_guilds_levels_7d_nonnegative"),
        ),
        sa.CheckConstraint(
            "guild_power_score IS NULL OR "
            "(guild_power_score >= 0 AND guild_power_score < 'Infinity'::double precision)",
            name=op.f("ck_classicrank_guilds_gp_score_nonnegative"),
        ),
        sa.CheckConstraint(
            "guild_power_rank IS NULL OR guild_power_rank > 0",
            name=op.f("ck_classicrank_guilds_gp_rank_positive"),
        ),
        sa.CheckConstraint(
            "guild_power_world_rank IS NULL OR guild_power_world_rank > 0",
            name=op.f("ck_classicrank_guilds_gp_world_rank_positive"),
        ),
        sa.CheckConstraint(
            "guild_power_rank_yesterday IS NULL OR guild_power_rank_yesterday > 0",
            name=op.f("ck_classicrank_guilds_gp_rank_yday_pos"),
        ),
        sa.CheckConstraint(
            "url IS NULL OR url ~ '[^[:space:]]'",
            name=op.f("ck_classicrank_guilds_url_nonempty"),
        ),
    )
    op.create_index(
        "ix_classicrank_guilds_world_fetched_at",
        "classicrank_guilds",
        ["world", "fetched_at"],
        unique=False,
    )

    # Store the latest full roster per guild to support future public roster display commands.
    op.create_table(
        "classicrank_guild_roster_members",
        sa.Column("world", sa.String(length=32, collation="C"), nullable=False),
        sa.Column("normalized_guild_name", sa.String(length=192, collation="C"), nullable=False),
        sa.Column("normalized_name", sa.String(length=75, collation="C"), nullable=False),
        sa.Column("name", sa.String(length=25), nullable=False),
        sa.Column("level", sa.BigInteger(), nullable=True),
        sa.Column("job", sa.String(length=64), nullable=True),
        sa.Column("role", sa.String(length=64), nullable=True),
        sa.Column("guild_master", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("joined_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("seen_in_game", sa.Boolean(), nullable=True),
        sa.Column("last_seen", sa.DateTime(timezone=True), nullable=True),
        sa.Column("levels_7d", sa.BigInteger(), nullable=True),
        sa.Column("probably_left", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.ForeignKeyConstraint(
            ["world", "normalized_guild_name"],
            ["classicrank_guilds.world", "classicrank_guilds.normalized_name"],
            name="fk_cr_guild_roster_members_guild",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "world",
            "normalized_guild_name",
            "normalized_name",
            name="pk_classicrank_guild_roster_members",
        ),
        sa.CheckConstraint(
            "world ~ '^[a-z0-9_-]+$'",
            name=op.f("ck_classicrank_guild_roster_members_world_format"),
        ),
        sa.CheckConstraint(
            "normalized_guild_name ~ '[^[:space:]]'",
            name=op.f("ck_classicrank_guild_roster_members_guild_key_nonempty"),
        ),
        sa.CheckConstraint(
            "normalized_name ~ '[^[:space:]]'",
            name=op.f("ck_classicrank_guild_roster_members_norm_name_nonempty"),
        ),
        sa.CheckConstraint(
            "name ~ '[^[:space:]]'",
            name=op.f("ck_classicrank_guild_roster_members_name_nonempty"),
        ),
        sa.CheckConstraint(
            "level IS NULL OR level >= 0",
            name=op.f("ck_classicrank_guild_roster_members_level_nonnegative"),
        ),
        sa.CheckConstraint(
            "job IS NULL OR job ~ '[^[:space:]]'",
            name=op.f("ck_classicrank_guild_roster_members_job_nonempty"),
        ),
        sa.CheckConstraint(
            "role IS NULL OR role ~ '[^[:space:]]'",
            name=op.f("ck_classicrank_guild_roster_members_role_nonempty"),
        ),
        sa.CheckConstraint(
            "levels_7d IS NULL OR levels_7d >= 0",
            name=op.f("ck_classicrank_guild_roster_members_levels_7d_nonnegative"),
        ),
    )

    # Immutable snapshots keep prior baselines intact across restarts and isolate mid-day registrations.
    op.create_table(
        "classicrank_guild_roster_snapshots",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("world", sa.String(length=32, collation="C"), nullable=False),
        sa.Column("normalized_guild_name", sa.String(length=192, collation="C"), nullable=False),
        sa.Column("snapshot_kind", sa.String(length=32), nullable=False),
        sa.Column("utc_day", sa.Date(), nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("member_count", sa.BigInteger(), nullable=False),
        sa.Column(
            "member_names",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_classicrank_guild_roster_snapshots"),
        sa.UniqueConstraint(
            "id",
            "world",
            "normalized_guild_name",
            name="uq_cr_guild_roster_snaps_id_world_guild",
        ),
        sa.CheckConstraint(
            "snapshot_kind IN ('daily', 'registration')",
            name=op.f("ck_classicrank_guild_roster_snapshots_snapshot_kind"),
        ),
        sa.CheckConstraint(
            "world ~ '^[a-z0-9_-]+$'",
            name=op.f("ck_classicrank_guild_roster_snapshots_world_format"),
        ),
        sa.CheckConstraint(
            "normalized_guild_name ~ '[^[:space:]]'",
            name=op.f("ck_classicrank_guild_roster_snapshots_guild_key_nonempty"),
        ),
        sa.CheckConstraint(
            "member_count >= 0",
            name=op.f("ck_classicrank_guild_roster_snapshots_member_count_nonneg"),
        ),
        sa.CheckConstraint(
            "member_count = coalesce(array_length(member_names, 1), 0)",
            name=op.f("ck_classicrank_guild_roster_snapshots_member_count_matches"),
        ),
    )
    op.create_index(
        "uq_cr_guild_roster_snaps_daily",
        "classicrank_guild_roster_snapshots",
        ["world", "normalized_guild_name", "utc_day"],
        unique=True,
        postgresql_where=sa.text("snapshot_kind = 'daily'"),
    )
    op.create_index(
        "ix_cr_guild_roster_snaps_daily_lookup",
        "classicrank_guild_roster_snapshots",
        ["world", "normalized_guild_name", sa.literal_column("utc_day DESC")],
        unique=False,
        postgresql_where=sa.text("snapshot_kind = 'daily'"),
    )

    # Dedicated guild roster watch config tables stay isolated from server_configs resets.
    op.create_table(
        "server_guild_roster_watch_configs",
        sa.Column("server_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("channel_id", sa.BigInteger(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("server_id", name="pk_server_guild_roster_watch_configs"),
        sa.CheckConstraint(
            "server_id > 0",
            name=op.f("ck_server_guild_roster_watch_configs_server_id_positive"),
        ),
        sa.CheckConstraint(
            "channel_id IS NULL OR channel_id > 0",
            name=op.f("ck_server_guild_roster_watch_configs_channel_id_positive"),
        ),
    )

    op.create_table(
        "server_guild_roster_watch_guilds",
        sa.Column("server_id", sa.BigInteger(), nullable=False),
        sa.Column("world", sa.String(length=32, collation="C"), nullable=False),
        sa.Column("normalized_guild_name", sa.String(length=192, collation="C"), nullable=False),
        sa.Column("guild_name", sa.String(length=64), nullable=False),
        sa.Column("sort_order", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("baseline_snapshot_id", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["server_id"],
            ["server_guild_roster_watch_configs.server_id"],
            name="fk_guild_roster_watch_guilds_server_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["baseline_snapshot_id", "world", "normalized_guild_name"],
            [
                "classicrank_guild_roster_snapshots.id",
                "classicrank_guild_roster_snapshots.world",
                "classicrank_guild_roster_snapshots.normalized_guild_name",
            ],
            name="fk_guild_roster_watch_guilds_baseline",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint(
            "server_id",
            "world",
            "normalized_guild_name",
            name="pk_server_guild_roster_watch_guilds",
        ),
        sa.CheckConstraint(
            "world ~ '^[a-z0-9_-]+$'",
            name=op.f("ck_server_guild_roster_watch_guilds_world_format"),
        ),
        sa.CheckConstraint(
            "normalized_guild_name ~ '[^[:space:]]'",
            name=op.f("ck_server_guild_roster_watch_guilds_guild_key_nonempty"),
        ),
        sa.CheckConstraint(
            "guild_name ~ '[^[:space:]]'",
            name=op.f("ck_server_guild_roster_watch_guilds_guild_name_nonempty"),
        ),
    )
    op.create_index(
        "ix_guild_watch_guilds_server_order",
        "server_guild_roster_watch_guilds",
        ["server_id", "sort_order", "normalized_guild_name"],
        unique=False,
    )
    op.create_index(
        "ix_guild_watch_guilds_world_key",
        "server_guild_roster_watch_guilds",
        ["world", "normalized_guild_name"],
        unique=False,
    )
    op.create_index(
        "ix_guild_watch_guilds_baseline",
        "server_guild_roster_watch_guilds",
        ["baseline_snapshot_id"],
        unique=False,
    )

    # Track per-server daily guild roster watch completions for grace-window idempotency.
    op.create_table(
        "guild_roster_watch_posts",
        sa.Column("server_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("utc_day", sa.Date(), nullable=False),
        sa.Column("departed_count", sa.BigInteger(), nullable=False),
        sa.Column("missing_guild_count", sa.BigInteger(), nullable=False),
        sa.Column("posted_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("server_id", "utc_day", name="pk_guild_roster_watch_posts"),
        sa.CheckConstraint(
            "server_id > 0",
            name=op.f("ck_guild_roster_watch_posts_server_id_positive"),
        ),
        sa.CheckConstraint(
            "departed_count >= 0",
            name=op.f("ck_guild_roster_watch_posts_departed_count_nonnegative"),
        ),
        sa.CheckConstraint(
            "missing_guild_count >= 0",
            name=op.f("ck_guild_roster_watch_posts_missing_guild_count_nonneg"),
        ),
    )
    op.create_index(
        "ix_guild_roster_watch_posts_day_server",
        "guild_roster_watch_posts",
        ["utc_day", "server_id"],
        unique=False,
    )


def downgrade() -> None:
    """Revert schema changes for revision 0016_guild_roster_watch."""
    op.drop_index("ix_guild_roster_watch_posts_day_server", table_name="guild_roster_watch_posts")
    op.drop_table("guild_roster_watch_posts")
    op.drop_index("ix_guild_watch_guilds_baseline", table_name="server_guild_roster_watch_guilds")
    op.drop_index("ix_guild_watch_guilds_world_key", table_name="server_guild_roster_watch_guilds")
    op.drop_index("ix_guild_watch_guilds_server_order", table_name="server_guild_roster_watch_guilds")
    op.drop_table("server_guild_roster_watch_guilds")
    op.drop_table("server_guild_roster_watch_configs")
    op.drop_index("ix_cr_guild_roster_snaps_daily_lookup", table_name="classicrank_guild_roster_snapshots")
    op.drop_index("uq_cr_guild_roster_snaps_daily", table_name="classicrank_guild_roster_snapshots")
    op.drop_table("classicrank_guild_roster_snapshots")
    op.drop_table("classicrank_guild_roster_members")
    op.drop_index("ix_classicrank_guilds_world_fetched_at", table_name="classicrank_guilds")
    op.drop_table("classicrank_guilds")
