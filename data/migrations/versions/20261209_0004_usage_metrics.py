"""Add usage_daily_counters, usage_daily_actors, and usage_daily_snapshots tables.

Revision ID: 0004_usage_metrics
Revises: 0003_fame_message_reply_id
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004_usage_metrics"
down_revision: str | Sequence[str] | None = "0003_fame_message_reply_id"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes for revision 0004_usage_metrics."""
    op.create_table(
        "usage_daily_counters",
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("server_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("metric_key", sa.String(length=128), nullable=False),
        sa.Column("user_type", sa.String(length=32), nullable=False),
        sa.Column("count", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("day", "server_id", "metric_key", "user_type", name="pk_usage_daily_counters"),
        sa.CheckConstraint("server_id >= 0", name=op.f("ck_usage_daily_counters_server_id_nonnegative")),
        sa.CheckConstraint("metric_key ~ '^[a-z0-9_.:-]+$'", name=op.f("ck_usage_daily_counters_metric_key_format")),
        sa.CheckConstraint("count >= 0", name=op.f("ck_usage_daily_counters_count_nonnegative")),
        sa.CheckConstraint(
            "user_type IN ('admin', 'regular', 'system', 'unknown')",
            name=op.f("ck_usage_daily_counters_user_type"),
        ),
    )
    op.create_index(
        "ix_usage_daily_counters_day_metric",
        "usage_daily_counters",
        ["day", "metric_key", "user_type"],
        unique=False,
    )
    op.create_index(
        "ix_usage_daily_counters_server_day",
        "usage_daily_counters",
        ["server_id", sa.literal_column("day DESC")],
        unique=False,
    )

    op.create_table(
        "usage_daily_actors",
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("server_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("user_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("user_type", sa.String(length=32), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("day", "server_id", "user_id", name="pk_usage_daily_actors"),
        sa.CheckConstraint("server_id > 0", name=op.f("ck_usage_daily_actors_server_id_positive")),
        sa.CheckConstraint("user_id > 0", name=op.f("ck_usage_daily_actors_user_id_positive")),
        sa.CheckConstraint(
            "last_seen_at >= first_seen_at",
            name=op.f("ck_usage_daily_actors_last_seen_after_first_seen"),
        ),
        sa.CheckConstraint(
            "user_type IN ('admin', 'regular', 'unknown')",
            name=op.f("ck_usage_daily_actors_user_type"),
        ),
    )
    op.create_index(
        "ix_usage_daily_actors_day_user_type",
        "usage_daily_actors",
        ["day", "user_type", "user_id"],
        unique=False,
    )
    op.create_index(
        "ix_usage_daily_actors_user_day",
        "usage_daily_actors",
        ["user_id", "day"],
        unique=False,
    )

    op.create_table(
        "usage_daily_snapshots",
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("server_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("member_count", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("active_parties", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("active_party_members", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("has_custom_config", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("day", "server_id", name="pk_usage_daily_snapshots"),
        sa.CheckConstraint("server_id > 0", name=op.f("ck_usage_daily_snapshots_server_id_positive")),
        sa.CheckConstraint("member_count >= 0", name=op.f("ck_usage_daily_snapshots_member_count_nonnegative")),
        sa.CheckConstraint("active_parties >= 0", name=op.f("ck_usage_daily_snapshots_active_parties_nonnegative")),
        sa.CheckConstraint(
            "active_party_members >= 0",
            name=op.f("ck_usage_daily_snapshots_active_party_members_nonnegative"),
        ),
    )


def downgrade() -> None:
    """Revert schema changes for revision 0004_usage_metrics."""
    op.drop_table("usage_daily_snapshots")

    op.drop_index("ix_usage_daily_actors_user_day", table_name="usage_daily_actors")
    op.drop_index("ix_usage_daily_actors_day_user_type", table_name="usage_daily_actors")
    op.drop_table("usage_daily_actors")

    op.drop_index("ix_usage_daily_counters_server_day", table_name="usage_daily_counters")
    op.drop_index("ix_usage_daily_counters_day_metric", table_name="usage_daily_counters")
    op.drop_table("usage_daily_counters")
