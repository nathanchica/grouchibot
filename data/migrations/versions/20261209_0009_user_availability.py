"""Add user availability tables.

Revision ID: 0009_user_availability
Revises: 0008_user_chars_global_unique
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009_user_availability"
down_revision: str | Sequence[str] | None = "0008_user_chars_global_unique"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes for revision 0009_user_availability."""
    op.create_table(
        "user_availability_profiles",
        sa.Column("user_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("user_id", name="pk_user_availability_profiles"),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["user_settings.user_id"],
            name="fk_user_availability_profiles_user_id_user_settings",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("user_id > 0", name=op.f("ck_user_availability_profiles_user_id_positive")),
    )

    op.create_table(
        "user_availability_windows",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("day_of_week", sa.SmallInteger(), nullable=False),
        sa.Column("start_minute", sa.SmallInteger(), nullable=False),
        sa.Column("end_minute", sa.SmallInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_user_availability_windows"),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["user_availability_profiles.user_id"],
            name="fk_user_avail_windows_user_id_profiles",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("user_id > 0", name=op.f("ck_user_availability_windows_user_id_positive")),
        sa.CheckConstraint(
            "day_of_week >= 0 AND day_of_week < 7",
            name=op.f("ck_user_availability_windows_day_of_week_range"),
        ),
        sa.CheckConstraint(
            "start_minute >= 0 AND start_minute < 1440",
            name=op.f("ck_user_availability_windows_start_minute_range"),
        ),
        sa.CheckConstraint(
            "end_minute > start_minute AND end_minute <= 1440",
            name=op.f("ck_user_availability_windows_end_minute_range"),
        ),
        sa.CheckConstraint(
            "mod(start_minute, 30) = 0 AND mod(end_minute, 30) = 0",
            name=op.f("ck_user_availability_windows_slot_granularity"),
        ),
    )
    op.create_index(
        "uq_user_avail_windows_user_day_start",
        "user_availability_windows",
        ["user_id", "day_of_week", "start_minute"],
        unique=True,
        postgresql_include=["end_minute"],
    )

    op.create_table(
        "user_availability_overrides",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("override_date", sa.Date(), nullable=False),
        sa.Column("override_mode", sa.String(length=32), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_user_availability_overrides"),
        sa.UniqueConstraint("user_id", "override_date", name="uq_user_avail_overrides_user_date"),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["user_availability_profiles.user_id"],
            name="fk_user_avail_overrides_user_id_profiles",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("user_id > 0", name=op.f("ck_user_availability_overrides_user_id_positive")),
        sa.CheckConstraint(
            "override_mode IN ('replace', 'add')",
            name=op.f("ck_user_availability_overrides_override_mode"),
        ),
    )
    op.create_index(
        "ix_user_avail_overrides_date",
        "user_availability_overrides",
        ["override_date"],
        unique=False,
    )

    op.create_table(
        "user_availability_override_windows",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("override_id", sa.BigInteger(), nullable=False),
        sa.Column("start_minute", sa.SmallInteger(), nullable=False),
        sa.Column("end_minute", sa.SmallInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_user_availability_override_windows"),
        sa.ForeignKeyConstraint(
            ["override_id"],
            ["user_availability_overrides.id"],
            name="fk_user_avail_override_windows_override_id",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "start_minute >= 0 AND start_minute < 1440",
            name=op.f("ck_user_availability_override_windows_start_minute_range"),
        ),
        sa.CheckConstraint(
            "end_minute > start_minute AND end_minute <= 2880",
            name=op.f("ck_user_availability_override_windows_end_minute_range"),
        ),
        sa.CheckConstraint(
            "end_minute - start_minute <= 1440",
            name=op.f("ck_user_availability_override_windows_duration_max_day"),
        ),
        sa.CheckConstraint(
            "mod(start_minute, 30) = 0 AND mod(end_minute, 30) = 0",
            name=op.f("ck_user_availability_override_windows_slot_granularity"),
        ),
    )
    op.create_index(
        "uq_user_avail_override_windows_override_start",
        "user_availability_override_windows",
        ["override_id", "start_minute"],
        unique=True,
        postgresql_include=["end_minute"],
    )


def downgrade() -> None:
    """Revert schema changes for revision 0009_user_availability."""
    op.drop_index(
        "uq_user_avail_override_windows_override_start",
        table_name="user_availability_override_windows",
    )
    op.drop_table("user_availability_override_windows")

    op.drop_index("ix_user_avail_overrides_date", table_name="user_availability_overrides")
    op.drop_table("user_availability_overrides")

    op.drop_index("uq_user_avail_windows_user_day_start", table_name="user_availability_windows")
    op.drop_table("user_availability_windows")

    op.drop_table("user_availability_profiles")
