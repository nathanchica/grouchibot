"""Cut over standalone rotation v2 tables and decouple rotations from parties.

Requires PostgreSQL 15 or newer because `rotation_playtime_sessions` uses
column-scoped `ON DELETE SET NULL (slot_id)`.

Revision ID: 0017_rotation_v2_cutover
Revises: 0016_guild_roster_watch
Create Date: 2026-12-29
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects import postgresql

from data.client import validate_postgresql_server_version

revision: str = "0017_rotation_v2_cutover"
down_revision: str | Sequence[str] | None = "0016_guild_roster_watch"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _grid_30m_check_sql(*, column_name: str) -> str:
    """Returns a PostgreSQL CHECK expression enforcing UTC `:00` or `:30` alignment."""
    utc_expr = f"{column_name} AT TIME ZONE 'UTC'"
    return f"date_trunc('minute', {utc_expr}) = ({utc_expr}) AND EXTRACT(MINUTE FROM {utc_expr}) IN (0, 30)"


def _drop_v1_rotation_tables() -> None:
    """Drops all 7 rotation v1 tables and their indexes in FK-safe reverse order."""
    op.drop_index("ix_rotation_opt_outs_end_utc", table_name="rotation_opt_outs")
    op.drop_index("ix_rotation_opt_outs_rotation_user_end", table_name="rotation_opt_outs")
    op.drop_table("rotation_opt_outs")

    op.drop_index("ix_rotation_fill_requests_rotation_status", table_name="rotation_fill_requests")
    op.drop_index("uq_rotation_fill_requests_active_shift", table_name="rotation_fill_requests")
    op.drop_index("ix_rotation_fill_requests_active_gap_end", table_name="rotation_fill_requests")
    op.drop_index("ix_rotation_fill_requests_next_escalation", table_name="rotation_fill_requests")
    op.drop_table("rotation_fill_requests")

    op.drop_index("ix_rotation_shifts_end_utc", table_name="rotation_shifts")
    op.drop_index("ix_rotation_shifts_seeking_fill_start", table_name="rotation_shifts")
    op.drop_index("ix_rotation_shifts_pinged_start", table_name="rotation_shifts")
    op.drop_index("ix_rotation_shifts_pending_start", table_name="rotation_shifts")
    op.drop_index("ix_rotation_shifts_rotation_end_start", table_name="rotation_shifts")
    op.drop_index("ix_rotation_shifts_slot_start_end", table_name="rotation_shifts")
    op.drop_table("rotation_shifts")

    op.drop_table("rotation_slot_priorities")

    op.drop_index("ix_rotation_slots_team_order", table_name="rotation_slots")
    op.drop_index("uq_rotation_slots_team_name", table_name="rotation_slots")
    op.drop_table("rotation_slots")

    op.drop_index("ix_rotation_teams_rotation_order", table_name="rotation_teams")
    op.drop_index("uq_rotation_teams_rotation_name", table_name="rotation_teams")
    op.drop_table("rotation_teams")

    op.drop_index("ix_rotations_running_horizon", table_name="rotations")
    op.drop_index("ix_rotations_server_status", table_name="rotations")
    op.drop_table("rotations")


def _create_v1_rotation_tables() -> None:
    """Recreates the 7 rotation v1 tables for downgrade back to revision 0016."""
    op.create_table(
        "rotations",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("server_id", sa.BigInteger(), nullable=False),
        sa.Column("party_kind", sa.String(length=32), server_default=sa.text("'rotation'"), nullable=False),
        sa.Column("status", sa.String(length=32), server_default=sa.text("'stopped'"), nullable=False),
        sa.Column("horizon_end_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sticky_message_id", sa.BigInteger(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_rotations"),
        sa.ForeignKeyConstraint(
            ["id", "server_id", "party_kind"],
            ["parties.id", "parties.server_id", "parties.party_kind"],
            name="fk_rotations_party_server_kind",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("id", "server_id", name="uq_rotations_id_server_id"),
        sa.CheckConstraint("party_kind = 'rotation'", name=op.f("ck_rotations_party_kind")),
        sa.CheckConstraint("server_id > 0", name=op.f("ck_rotations_server_id_positive")),
        sa.CheckConstraint(
            "sticky_message_id IS NULL OR sticky_message_id > 0",
            name=op.f("ck_rotations_sticky_message_id_positive"),
        ),
        sa.CheckConstraint(
            "(status = 'stopped' AND horizon_end_utc IS NULL) OR (status = 'running' AND horizon_end_utc IS NOT NULL)",
            name=op.f("ck_rotations_horizon_status"),
        ),
        sa.CheckConstraint("status IN ('stopped', 'running')", name=op.f("ck_rotations_status")),
    )
    op.create_index("ix_rotations_server_status", "rotations", ["server_id", "status"], unique=False)
    op.create_index(
        "ix_rotations_running_horizon",
        "rotations",
        ["horizon_end_utc"],
        unique=False,
        postgresql_where=sa.text("status = 'running'"),
    )

    op.create_table(
        "rotation_teams",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("rotation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=50), nullable=False),
        sa.Column("sort_order", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_rotation_teams"),
        sa.UniqueConstraint("rotation_id", "id", name="uq_rotation_teams_rotation_id_id"),
        sa.ForeignKeyConstraint(
            ["rotation_id"],
            ["rotations.id"],
            name="fk_rotation_teams_rotation_id_rotations",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("name ~ '[^[:space:]]'", name=op.f("ck_rotation_teams_name_nonempty")),
    )
    op.create_index(
        "uq_rotation_teams_rotation_name",
        "rotation_teams",
        ["rotation_id", sa.literal_column("lower(name)")],
        unique=True,
    )
    op.create_index(
        "ix_rotation_teams_rotation_order",
        "rotation_teams",
        ["rotation_id", "sort_order", "id"],
        unique=False,
    )

    op.create_table(
        "rotation_slots",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("rotation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("team_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=30), nullable=False),
        sa.Column("sort_order", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("seeded_user_id", sa.BigInteger(), nullable=True),
        sa.Column("seeded_duration_seconds", sa.Integer(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_rotation_slots"),
        sa.ForeignKeyConstraint(
            ["rotation_id", "team_id"],
            ["rotation_teams.rotation_id", "rotation_teams.id"],
            name="fk_rotation_slots_rotation_team",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("rotation_id", "id", name="uq_rotation_slots_rotation_id_id"),
        sa.CheckConstraint("name ~ '[^[:space:]]'", name=op.f("ck_rotation_slots_name_nonempty")),
        sa.CheckConstraint(
            "seeded_user_id IS NULL OR seeded_user_id > 0",
            name=op.f("ck_rotation_slots_seeded_user_id_positive"),
        ),
        sa.CheckConstraint(
            "seeded_duration_seconds IS NULL OR "
            "(seeded_user_id IS NOT NULL AND seeded_duration_seconds > 0 "
            "AND seeded_duration_seconds <= 64800 AND mod(seeded_duration_seconds, 1800) = 0)",
            name=op.f("ck_rotation_slots_seeded_duration_valid"),
        ),
    )
    op.create_index(
        "uq_rotation_slots_team_name",
        "rotation_slots",
        ["team_id", sa.literal_column("lower(name)")],
        unique=True,
    )
    op.create_index(
        "ix_rotation_slots_team_order",
        "rotation_slots",
        ["team_id", "sort_order", "id"],
        unique=False,
    )

    op.create_table(
        "rotation_slot_priorities",
        sa.Column("slot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("added_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("slot_id", "user_id", name="pk_rotation_slot_priorities"),
        sa.ForeignKeyConstraint(
            ["slot_id"],
            ["rotation_slots.id"],
            name="fk_rotation_slot_priorities_slot_id_rotation_slots",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("user_id > 0", name=op.f("ck_rotation_slot_priorities_user_id_positive")),
    )

    op.create_table(
        "rotation_shifts",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("rotation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("slot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("server_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("start_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("checkin_status", sa.String(length=32), nullable=False),
        sa.Column("checkin_message_id", sa.BigInteger(), nullable=True),
        sa.Column("checkin_pinged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_rotation_shifts"),
        sa.ForeignKeyConstraint(
            ["rotation_id", "server_id"],
            ["rotations.id", "rotations.server_id"],
            name="fk_rotation_shifts_rotation_server",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["rotation_id", "slot_id"],
            ["rotation_slots.rotation_id", "rotation_slots.id"],
            name="fk_rotation_shifts_rotation_slot",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("rotation_id", "slot_id", "id", name="uq_rotation_shifts_rotation_id_slot_id_id"),
        sa.CheckConstraint("server_id > 0", name=op.f("ck_rotation_shifts_server_id_positive")),
        sa.CheckConstraint("user_id > 0", name=op.f("ck_rotation_shifts_user_id_positive")),
        sa.CheckConstraint(
            "end_utc > start_utc AND end_utc <= start_utc + interval '18 hours'",
            name=op.f("ck_rotation_shifts_max_duration"),
        ),
        sa.CheckConstraint(
            "checkin_message_id IS NULL OR checkin_message_id > 0",
            name=op.f("ck_rotation_shifts_checkin_message_id_positive"),
        ),
        sa.CheckConstraint("source IN ('auto', 'manual', 'fill')", name=op.f("ck_rotation_shifts_source")),
        sa.CheckConstraint(
            "checkin_status IN ('not_required', 'pending', 'pinged', 'confirmed', 'seeking_fill')",
            name=op.f("ck_rotation_shifts_checkin_status"),
        ),
        postgresql.ExcludeConstraint(
            ("slot_id", "="),
            (sa.func.tstzrange(sa.column("start_utc"), sa.column("end_utc"), "[)"), "&&"),
            name="excl_rotation_shifts_slot_time",
            using="gist",
            deferrable=True,
            initially="IMMEDIATE",
        ),
        postgresql.ExcludeConstraint(
            ("server_id", "="),
            ("user_id", "="),
            (sa.func.tstzrange(sa.column("start_utc"), sa.column("end_utc"), "[)"), "&&"),
            name="excl_rotation_shifts_server_user_time",
            using="gist",
            deferrable=True,
            initially="IMMEDIATE",
        ),
    )
    op.create_index(
        "ix_rotation_shifts_slot_start_end",
        "rotation_shifts",
        ["slot_id", "start_utc", "end_utc"],
        unique=False,
    )
    op.create_index(
        "ix_rotation_shifts_rotation_end_start",
        "rotation_shifts",
        ["rotation_id", "end_utc", "start_utc"],
        unique=False,
    )
    op.create_index(
        "ix_rotation_shifts_pending_start",
        "rotation_shifts",
        ["start_utc"],
        unique=False,
        postgresql_where=sa.text("checkin_status = 'pending'"),
    )
    op.create_index(
        "ix_rotation_shifts_pinged_start",
        "rotation_shifts",
        ["checkin_pinged_at", "start_utc"],
        unique=False,
        postgresql_where=sa.text("checkin_status = 'pinged'"),
    )
    op.create_index(
        "ix_rotation_shifts_seeking_fill_start",
        "rotation_shifts",
        ["start_utc"],
        unique=False,
        postgresql_where=sa.text("checkin_status = 'seeking_fill'"),
    )
    op.create_index("ix_rotation_shifts_end_utc", "rotation_shifts", ["end_utc"], unique=False)

    op.create_table(
        "rotation_fill_requests",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("rotation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("slot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("shift_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("requested_by_user_id", sa.BigInteger(), nullable=True),
        sa.Column("reason", sa.String(length=32), nullable=False),
        sa.Column("gap_start_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("gap_end_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column(
            "pinged_user_ids",
            postgresql.ARRAY(sa.BigInteger()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("next_escalation_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("prompt_message_id", sa.BigInteger(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_rotation_fill_requests"),
        sa.ForeignKeyConstraint(
            ["rotation_id", "slot_id"],
            ["rotation_slots.rotation_id", "rotation_slots.id"],
            name="fk_rotation_fill_requests_rotation_slot",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["rotation_id", "slot_id", "shift_id"],
            ["rotation_shifts.rotation_id", "rotation_shifts.slot_id", "rotation_shifts.id"],
            name="fk_rotation_fill_requests_shift",
            ondelete="SET NULL (shift_id)",
        ),
        sa.CheckConstraint(
            "requested_by_user_id IS NULL OR requested_by_user_id > 0",
            name=op.f("ck_rotation_fill_requests_requested_by_user_id_positive"),
        ),
        sa.CheckConstraint("gap_end_utc > gap_start_utc", name=op.f("ck_rotation_fill_requests_gap_end_after_start")),
        sa.CheckConstraint(
            "prompt_message_id IS NULL OR prompt_message_id > 0",
            name=op.f("ck_rotation_fill_requests_prompt_message_id_positive"),
        ),
        sa.CheckConstraint(
            "reason IN ('cover_requested', 'checkin_unconfirmed', 'checkin_declined', 'slot_vacated')",
            name=op.f("ck_rotation_fill_requests_reason"),
        ),
        sa.CheckConstraint(
            "status IN ('active', 'filled', 'expired', 'cancelled')",
            name=op.f("ck_rotation_fill_requests_status"),
        ),
    )
    op.create_index(
        "ix_rotation_fill_requests_next_escalation",
        "rotation_fill_requests",
        ["next_escalation_at"],
        unique=False,
        postgresql_where=sa.text("status = 'active' AND next_escalation_at IS NOT NULL"),
    )
    op.create_index(
        "ix_rotation_fill_requests_active_gap_end",
        "rotation_fill_requests",
        ["gap_end_utc"],
        unique=False,
        postgresql_where=sa.text("status = 'active'"),
    )
    op.create_index(
        "uq_rotation_fill_requests_active_shift",
        "rotation_fill_requests",
        ["shift_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active' AND shift_id IS NOT NULL"),
    )
    op.create_index(
        "ix_rotation_fill_requests_rotation_status",
        "rotation_fill_requests",
        ["rotation_id", "status"],
        unique=False,
    )

    op.create_table(
        "rotation_opt_outs",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("rotation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("start_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reason", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_rotation_opt_outs"),
        sa.ForeignKeyConstraint(
            ["rotation_id"],
            ["rotations.id"],
            name="fk_rotation_opt_outs_rotation_id_rotations",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("user_id > 0", name=op.f("ck_rotation_opt_outs_user_id_positive")),
        sa.CheckConstraint("end_utc > start_utc", name=op.f("ck_rotation_opt_outs_end_after_start")),
        sa.CheckConstraint(
            "reason IN ('cover_requested', 'checkin_declined', 'checkin_unconfirmed', "
            "'slot_unassigned', 'shift_dropped')",
            name=op.f("ck_rotation_opt_outs_reason"),
        ),
    )
    op.create_index(
        "ix_rotation_opt_outs_rotation_user_end",
        "rotation_opt_outs",
        ["rotation_id", "user_id", "end_utc"],
        unique=False,
    )
    op.create_index("ix_rotation_opt_outs_end_utc", "rotation_opt_outs", ["end_utc"], unique=False)


def _create_v2_rotation_tables() -> None:
    """Creates all 12 standalone rotation v2 tables, constraints, and indexes."""
    op.create_table(
        "rotations",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("server_id", sa.BigInteger(), nullable=False),
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.String(length=50), nullable=False),
        sa.Column("alias", sa.String(length=8, collation="C"), nullable=False),
        sa.Column("access", sa.String(length=32), server_default=sa.text("'public'"), nullable=False),
        sa.Column("description", sa.String(length=200), nullable=True),
        sa.Column("role_id", sa.BigInteger(), nullable=True),
        sa.Column("status", sa.String(length=32), server_default=sa.text("'stopped'"), nullable=False),
        sa.Column("horizon_end_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sticky_message_id", sa.BigInteger(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_rotations"),
        sa.UniqueConstraint("id", "server_id", name="uq_rotations_id_server_id"),
        sa.UniqueConstraint("server_id", "alias", name="uq_rotations_server_id_alias"),
        sa.UniqueConstraint("server_id", "channel_id", name="uq_rotations_server_id_channel_id"),
        sa.CheckConstraint("server_id > 0", name=op.f("ck_rotations_server_id_positive")),
        sa.CheckConstraint("channel_id > 0", name=op.f("ck_rotations_channel_id_positive")),
        sa.CheckConstraint("created_by > 0", name=op.f("ck_rotations_created_by_positive")),
        sa.CheckConstraint("role_id IS NULL OR role_id > 0", name=op.f("ck_rotations_role_id_positive")),
        sa.CheckConstraint(
            "sticky_message_id IS NULL OR sticky_message_id > 0",
            name=op.f("ck_rotations_sticky_message_id_positive"),
        ),
        sa.CheckConstraint("name ~ '[^[:space:]]'", name=op.f("ck_rotations_name_nonempty")),
        sa.CheckConstraint("alias ~ '^[a-z0-9_-]{1,8}$'", name=op.f("ck_rotations_alias_format")),
        sa.CheckConstraint(
            "description IS NULL OR description ~ '[^[:space:]]'",
            name=op.f("ck_rotations_description_nonempty"),
        ),
        sa.CheckConstraint(
            "(status = 'stopped' AND horizon_end_utc IS NULL) OR (status = 'running' AND horizon_end_utc IS NOT NULL)",
            name=op.f("ck_rotations_horizon_status"),
        ),
        sa.CheckConstraint(
            "status != 'running' OR started_at IS NOT NULL",
            name=op.f("ck_rotations_running_started_at"),
        ),
        sa.CheckConstraint(
            "horizon_end_utc IS NULL OR started_at IS NULL OR horizon_end_utc > started_at",
            name=op.f("ck_rotations_horizon_after_started"),
        ),
        sa.CheckConstraint(
            f"horizon_end_utc IS NULL OR ({_grid_30m_check_sql(column_name='horizon_end_utc')})",
            name=op.f("ck_rotations_horizon_30m_grid"),
        ),
        sa.CheckConstraint("access IN ('public', 'private')", name=op.f("ck_rotations_access")),
        sa.CheckConstraint("status IN ('stopped', 'running')", name=op.f("ck_rotations_status")),
    )
    op.create_index(
        "uq_rotations_server_role_id",
        "rotations",
        ["server_id", "role_id"],
        unique=True,
        postgresql_where=sa.text("role_id IS NOT NULL"),
    )
    op.create_index("ix_rotations_server_status", "rotations", ["server_id", "status"], unique=False)
    op.create_index(
        "ix_rotations_running_horizon",
        "rotations",
        ["horizon_end_utc"],
        unique=False,
        postgresql_where=sa.text("status = 'running'"),
    )

    op.create_table(
        "rotation_leaders",
        sa.Column("rotation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("promoted_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("sort_order", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.PrimaryKeyConstraint("rotation_id", "user_id", name="pk_rotation_leaders"),
        sa.CheckConstraint("user_id > 0", name=op.f("ck_rotation_leaders_user_id_positive")),
        sa.ForeignKeyConstraint(
            ["rotation_id"],
            ["rotations.id"],
            name="fk_rotation_leaders_rotation_id_rotations",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_rotation_leaders_user_rotation", "rotation_leaders", ["user_id", "rotation_id"], unique=False)
    op.create_index(
        "ix_rotation_leaders_rotation_order",
        "rotation_leaders",
        ["rotation_id", "promoted_at", "sort_order", "user_id"],
        unique=False,
    )

    op.create_table(
        "rotation_members",
        sa.Column("rotation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("joined_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("sort_order", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.PrimaryKeyConstraint("rotation_id", "user_id", name="pk_rotation_members"),
        sa.CheckConstraint("user_id > 0", name=op.f("ck_rotation_members_user_id_positive")),
        sa.ForeignKeyConstraint(
            ["rotation_id"],
            ["rotations.id"],
            name="fk_rotation_members_rotation_id_rotations",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_rotation_members_user_rotation", "rotation_members", ["user_id", "rotation_id"], unique=False)
    op.create_index(
        "ix_rotation_members_rotation_order",
        "rotation_members",
        ["rotation_id", "joined_at", "sort_order", "user_id"],
        unique=False,
    )

    op.create_table(
        "rotation_teams",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("rotation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=50), nullable=False),
        sa.Column("sort_order", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_rotation_teams"),
        sa.UniqueConstraint("rotation_id", "id", name="uq_rotation_teams_rotation_id_id"),
        sa.CheckConstraint("name ~ '[^[:space:]]'", name=op.f("ck_rotation_teams_name_nonempty")),
        sa.ForeignKeyConstraint(
            ["rotation_id"],
            ["rotations.id"],
            name="fk_rotation_teams_rotation_id_rotations",
            ondelete="CASCADE",
        ),
    )
    op.create_index(
        "uq_rotation_teams_rotation_name",
        "rotation_teams",
        ["rotation_id", sa.literal_column("lower(name)")],
        unique=True,
    )
    op.create_index(
        "ix_rotation_teams_rotation_order",
        "rotation_teams",
        ["rotation_id", "sort_order", "id"],
        unique=False,
    )

    op.create_table(
        "rotation_slots",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("rotation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("team_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=30), nullable=False),
        sa.Column("sort_order", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("seeded_user_id", sa.BigInteger(), nullable=True),
        sa.Column("seeded_block_count", sa.SmallInteger(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_rotation_slots"),
        sa.ForeignKeyConstraint(
            ["rotation_id", "team_id"],
            ["rotation_teams.rotation_id", "rotation_teams.id"],
            name="fk_rotation_slots_rotation_team",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("rotation_id", "id", name="uq_rotation_slots_rotation_id_id"),
        sa.CheckConstraint("name ~ '[^[:space:]]'", name=op.f("ck_rotation_slots_name_nonempty")),
        sa.CheckConstraint(
            "(seeded_user_id IS NULL AND seeded_block_count IS NULL) OR "
            "(seeded_user_id IS NOT NULL AND seeded_user_id > 0 AND seeded_block_count IS NOT NULL "
            "AND seeded_block_count >= 1)",
            name=op.f("ck_rotation_slots_seeded_pair_valid"),
        ),
    )
    op.create_index(
        "uq_rotation_slots_team_name",
        "rotation_slots",
        ["team_id", sa.literal_column("lower(name)")],
        unique=True,
    )
    op.create_index(
        "ix_rotation_slots_team_order",
        "rotation_slots",
        ["team_id", "sort_order", "id"],
        unique=False,
    )
    op.create_index(
        "uq_rotation_slots_rotation_seeded_user",
        "rotation_slots",
        ["rotation_id", "seeded_user_id"],
        unique=True,
        postgresql_where=sa.text("seeded_user_id IS NOT NULL"),
    )

    op.create_table(
        "rotation_slot_priorities",
        sa.Column("slot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("rotation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("added_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("slot_id", "user_id", name="pk_rotation_slot_priorities"),
        sa.ForeignKeyConstraint(
            ["rotation_id", "slot_id"],
            ["rotation_slots.rotation_id", "rotation_slots.id"],
            name="fk_rotation_slot_priorities_rotation_slot",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["rotation_id", "user_id"],
            ["rotation_members.rotation_id", "rotation_members.user_id"],
            name="fk_rotation_slot_priorities_rotation_member",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("user_id > 0", name=op.f("ck_rotation_slot_priorities_user_id_positive")),
    )
    op.create_index(
        "ix_rot_slot_priorities_rot_user",
        "rotation_slot_priorities",
        ["rotation_id", "user_id"],
        unique=False,
    )

    op.create_table(
        "rotation_blocks",
        sa.Column("slot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("block_start_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("rotation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("server_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("state", sa.String(length=32), nullable=False),
        sa.Column("starts_new_stint", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("slot_id", "block_start_utc", name="pk_rotation_blocks"),
        sa.UniqueConstraint("server_id", "user_id", "block_start_utc", name="uq_rotation_blocks_server_user_block"),
        sa.ForeignKeyConstraint(
            ["rotation_id", "server_id"],
            ["rotations.id", "rotations.server_id"],
            name="fk_rotation_blocks_rotation_server",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["rotation_id", "slot_id"],
            ["rotation_slots.rotation_id", "rotation_slots.id"],
            name="fk_rotation_blocks_rotation_slot",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("server_id > 0", name=op.f("ck_rotation_blocks_server_id_positive")),
        sa.CheckConstraint("user_id > 0", name=op.f("ck_rotation_blocks_user_id_positive")),
        sa.CheckConstraint(
            _grid_30m_check_sql(column_name="block_start_utc"),
            name=op.f("ck_rotation_blocks_block_start_30m_grid"),
        ),
        sa.CheckConstraint("source IN ('auto', 'manual', 'claim', 'seed')", name=op.f("ck_rotation_blocks_source")),
        sa.CheckConstraint(
            "state IN ('unconfirmed', 'confirmed', 'needs_cover')",
            name=op.f("ck_rotation_blocks_state"),
        ),
    )
    op.create_index(
        "ix_rotation_blocks_rotation_start",
        "rotation_blocks",
        ["rotation_id", "block_start_utc"],
        unique=False,
    )
    op.create_index("ix_rotation_blocks_user_start", "rotation_blocks", ["user_id", "block_start_utc"], unique=False)
    op.create_index(
        "ix_rotation_blocks_unconfirmed_start",
        "rotation_blocks",
        ["block_start_utc"],
        unique=False,
        postgresql_where=sa.text("state = 'unconfirmed'"),
    )
    op.create_index("ix_rotation_blocks_start", "rotation_blocks", ["block_start_utc"], unique=False)

    op.create_table(
        "rotation_checkins",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("rotation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("slot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("shift_start_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("shift_end_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=32), server_default=sa.text("'pinged'"), nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=True),
        sa.Column("pinged_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_rotation_checkins"),
        sa.ForeignKeyConstraint(
            ["rotation_id", "slot_id"],
            ["rotation_slots.rotation_id", "rotation_slots.id"],
            name="fk_rotation_checkins_rotation_slot",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("user_id > 0", name=op.f("ck_rotation_checkins_user_id_positive")),
        sa.CheckConstraint(
            "message_id IS NULL OR message_id > 0",
            name=op.f("ck_rotation_checkins_message_id_positive"),
        ),
        sa.CheckConstraint(
            _grid_30m_check_sql(column_name="shift_start_utc"),
            name=op.f("ck_rotation_checkins_shift_start_30m_grid"),
        ),
        sa.CheckConstraint(
            _grid_30m_check_sql(column_name="shift_end_utc"),
            name=op.f("ck_rotation_checkins_shift_end_30m_grid"),
        ),
        sa.CheckConstraint("shift_end_utc > shift_start_utc", name=op.f("ck_rotation_checkins_shift_window_valid")),
        sa.CheckConstraint(
            "deadline_at >= pinged_at AND deadline_at <= shift_start_utc",
            name=op.f("ck_rotation_checkins_deadline_window_valid"),
        ),
        sa.CheckConstraint(
            "(status = 'pinged' AND resolved_at IS NULL) OR (status != 'pinged' AND resolved_at IS NOT NULL)",
            name=op.f("ck_rotation_checkins_resolved_status_valid"),
        ),
        sa.CheckConstraint(
            "status IN ('pinged', 'confirmed', 'declined', 'expired', 'cancelled')",
            name=op.f("ck_rotation_checkins_status"),
        ),
    )
    op.create_index(
        "uq_rotation_checkins_active_slot_start",
        "rotation_checkins",
        ["slot_id", "shift_start_utc"],
        unique=True,
        postgresql_where=sa.text("status = 'pinged'"),
    )
    op.create_index(
        "ix_rotation_checkins_pinged_deadline",
        "rotation_checkins",
        ["deadline_at"],
        unique=False,
        postgresql_where=sa.text("status = 'pinged'"),
    )
    op.create_index(
        "ix_rotation_checkins_rotation_status",
        "rotation_checkins",
        ["rotation_id", "status"],
        unique=False,
    )
    op.create_index("ix_rotation_checkins_shift_end", "rotation_checkins", ["shift_end_utc"], unique=False)

    op.create_table(
        "rotation_fill_requests",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("rotation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("slot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("holder_user_id", sa.BigInteger(), nullable=True),
        sa.Column("requested_by_user_id", sa.BigInteger(), nullable=True),
        sa.Column("reason", sa.String(length=32), nullable=False),
        sa.Column("gap_start_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("gap_end_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("current_target_block_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=32), server_default=sa.text("'active'"), nullable=False),
        sa.Column(
            "pinged_user_ids",
            postgresql.ARRAY(sa.BigInteger()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("next_ping_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("prompt_message_id", sa.BigInteger(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_rotation_fill_requests"),
        sa.ForeignKeyConstraint(
            ["rotation_id", "slot_id"],
            ["rotation_slots.rotation_id", "rotation_slots.id"],
            name="fk_rotation_fill_requests_rotation_slot",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "holder_user_id IS NULL OR holder_user_id > 0",
            name=op.f("ck_rotation_fill_requests_holder_user_id_positive"),
        ),
        sa.CheckConstraint(
            "requested_by_user_id IS NULL OR requested_by_user_id > 0",
            name=op.f("ck_rotation_fill_requests_requested_by_positive"),
        ),
        sa.CheckConstraint(
            "prompt_message_id IS NULL OR prompt_message_id > 0",
            name=op.f("ck_rotation_fill_requests_prompt_msg_id_positive"),
        ),
        sa.CheckConstraint(
            _grid_30m_check_sql(column_name="gap_start_utc"),
            name=op.f("ck_rotation_fill_requests_gap_start_30m_grid"),
        ),
        sa.CheckConstraint(
            _grid_30m_check_sql(column_name="gap_end_utc"),
            name=op.f("ck_rotation_fill_requests_gap_end_30m_grid"),
        ),
        sa.CheckConstraint(
            _grid_30m_check_sql(column_name="current_target_block_utc"),
            name=op.f("ck_rotation_fill_requests_current_target_30m"),
        ),
        sa.CheckConstraint("gap_end_utc > gap_start_utc", name=op.f("ck_rotation_fill_requests_gap_end_after_start")),
        sa.CheckConstraint(
            "current_target_block_utc >= gap_start_utc AND current_target_block_utc < gap_end_utc",
            name=op.f("ck_rotation_fill_requests_current_target_in_gap"),
        ),
        sa.CheckConstraint(
            "holder_user_id IS NULL OR reason = 'cover_requested'",
            name=op.f("ck_rotation_fill_requests_holder_only_for_cover"),
        ),
        sa.CheckConstraint(
            "status = 'active' OR next_ping_at IS NULL",
            name=op.f("ck_rotation_fill_requests_closed_no_next_ping"),
        ),
        postgresql.ExcludeConstraint(
            ("slot_id", "="),
            (sa.func.tstzrange(sa.column("gap_start_utc"), sa.column("gap_end_utc"), "[)"), "&&"),
            name="excl_rotation_fill_requests_active_slot_gap",
            using="gist",
            where=sa.text("status = 'active'"),
        ),
        sa.CheckConstraint(
            "reason IN ('cover_requested', 'checkin_declined', 'checkin_expired', 'shift_dropped', "
            "'slot_unassigned', 'member_removed', 'restricted', 'rotation_started')",
            name=op.f("ck_rotation_fill_requests_reason"),
        ),
        sa.CheckConstraint(
            "status IN ('active', 'filled', 'expired', 'cancelled')",
            name=op.f("ck_rotation_fill_requests_status"),
        ),
    )
    op.create_index(
        "uq_rotation_fill_requests_active_slot_holder",
        "rotation_fill_requests",
        ["slot_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active' AND holder_user_id IS NOT NULL"),
    )
    op.create_index(
        "ix_rotation_fill_requests_next_ping",
        "rotation_fill_requests",
        ["next_ping_at"],
        unique=False,
        postgresql_where=sa.text("status = 'active' AND next_ping_at IS NOT NULL"),
    )
    op.create_index(
        "ix_rotation_fill_requests_active_target_block",
        "rotation_fill_requests",
        ["current_target_block_utc"],
        unique=False,
        postgresql_where=sa.text("status = 'active'"),
    )
    op.create_index(
        "ix_rotation_fill_requests_active_gap_end",
        "rotation_fill_requests",
        ["gap_end_utc"],
        unique=False,
        postgresql_where=sa.text("status = 'active'"),
    )
    op.create_index(
        "ix_rotation_fill_requests_rotation_status",
        "rotation_fill_requests",
        ["rotation_id", "status"],
        unique=False,
    )

    op.create_table(
        "rotation_opt_outs",
        sa.Column("rotation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("block_start_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reason", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("rotation_id", "user_id", "block_start_utc", name="pk_rotation_opt_outs"),
        sa.ForeignKeyConstraint(
            ["rotation_id"],
            ["rotations.id"],
            name="fk_rotation_opt_outs_rotation_id_rotations",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("user_id > 0", name=op.f("ck_rotation_opt_outs_user_id_positive")),
        sa.CheckConstraint(
            _grid_30m_check_sql(column_name="block_start_utc"),
            name=op.f("ck_rotation_opt_outs_block_start_30m_grid"),
        ),
        sa.CheckConstraint(
            "reason IN ('cover_requested', 'checkin_declined', 'checkin_expired', 'shift_dropped', 'slot_unassigned')",
            name=op.f("ck_rotation_opt_outs_reason"),
        ),
    )
    op.create_index(
        "ix_rotation_opt_outs_rotation_block",
        "rotation_opt_outs",
        ["rotation_id", "block_start_utc"],
        unique=False,
    )
    op.create_index("ix_rotation_opt_outs_block_start", "rotation_opt_outs", ["block_start_utc"], unique=False)

    op.create_table(
        "rotation_playtime_sessions",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("rotation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("server_id", sa.BigInteger(), nullable=False),
        sa.Column("slot_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("end_reason", sa.String(length=32), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_rotation_playtime_sessions"),
        sa.ForeignKeyConstraint(
            ["rotation_id", "server_id"],
            ["rotations.id", "rotations.server_id"],
            name="fk_rotation_playtime_sessions_rotation_server",
            ondelete="CASCADE",
        ),
        # Column-scoped SET NULL (slot_id) requires PostgreSQL 15+ so rotation_id stays intact.
        sa.ForeignKeyConstraint(
            ["rotation_id", "slot_id"],
            ["rotation_slots.rotation_id", "rotation_slots.id"],
            name="fk_rotation_playtime_sessions_rotation_slot",
            ondelete="SET NULL (slot_id)",
        ),
        sa.CheckConstraint("server_id > 0", name=op.f("ck_rotation_playtime_sessions_server_id_positive")),
        sa.CheckConstraint("user_id > 0", name=op.f("ck_rotation_playtime_sessions_user_id_positive")),
        sa.CheckConstraint(
            "ended_at IS NULL OR ended_at >= started_at",
            name=op.f("ck_rotation_playtime_sessions_ended_after_start"),
        ),
        sa.CheckConstraint(
            "(ended_at IS NULL AND end_reason IS NULL) OR (ended_at IS NOT NULL AND end_reason IS NOT NULL)",
            name=op.f("ck_rotation_playtime_sessions_end_reason_consistency"),
        ),
        sa.CheckConstraint(
            "ended_at IS NOT NULL OR slot_id IS NOT NULL",
            name=op.f("ck_rotation_playtime_sessions_active_session_has_slot"),
        ),
        sa.CheckConstraint(
            "end_reason IN ('shift_ended', 'claimed_handoff', 'dropped', 'unassigned', 'overwritten', "
            "'swapped', 'member_removed', 'restricted', 'rotation_stopped', 'slot_deleted')",
            name=op.f("ck_rotation_playtime_sessions_end_reason"),
        ),
    )
    op.create_index(
        "uq_rotation_playtime_sessions_active_slot",
        "rotation_playtime_sessions",
        ["slot_id"],
        unique=True,
        postgresql_where=sa.text("ended_at IS NULL AND slot_id IS NOT NULL"),
    )
    op.create_index(
        "uq_rotation_playtime_sessions_active_server_user",
        "rotation_playtime_sessions",
        ["server_id", "user_id"],
        unique=True,
        postgresql_where=sa.text("ended_at IS NULL"),
    )
    op.create_index(
        "ix_rotation_playtime_sessions_rot_user_ended",
        "rotation_playtime_sessions",
        ["rotation_id", "user_id", "ended_at"],
        unique=False,
    )
    op.create_index(
        "ix_rotation_playtime_sessions_ended_closed",
        "rotation_playtime_sessions",
        ["ended_at"],
        unique=False,
        postgresql_where=sa.text("ended_at IS NOT NULL"),
    )

    op.create_table(
        "rotation_playtime_totals",
        sa.Column("rotation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("total_seconds", sa.BigInteger(), server_default=sa.text("'0'"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("rotation_id", "user_id", name="pk_rotation_playtime_totals"),
        sa.ForeignKeyConstraint(
            ["rotation_id"],
            ["rotations.id"],
            name="fk_rotation_playtime_totals_rotation_id_rotations",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("user_id > 0", name=op.f("ck_rotation_playtime_totals_user_id_positive")),
        sa.CheckConstraint(
            "total_seconds >= 0",
            name=op.f("ck_rotation_playtime_totals_total_seconds_nonnegative"),
        ),
    )
    op.create_index(
        "ix_rot_playtime_totals_rot_seconds",
        "rotation_playtime_totals",
        ["rotation_id", sa.column("total_seconds").desc(), "user_id"],
        unique=False,
    )


def _drop_v2_rotation_tables() -> None:
    """Drops all 12 rotation v2 tables and their indexes in FK-safe reverse order."""
    op.drop_index("ix_rot_playtime_totals_rot_seconds", table_name="rotation_playtime_totals")
    op.drop_table("rotation_playtime_totals")

    op.drop_index("ix_rotation_playtime_sessions_ended_closed", table_name="rotation_playtime_sessions")
    op.drop_index("ix_rotation_playtime_sessions_rot_user_ended", table_name="rotation_playtime_sessions")
    op.drop_index("uq_rotation_playtime_sessions_active_server_user", table_name="rotation_playtime_sessions")
    op.drop_index("uq_rotation_playtime_sessions_active_slot", table_name="rotation_playtime_sessions")
    op.drop_table("rotation_playtime_sessions")

    op.drop_index("ix_rotation_opt_outs_block_start", table_name="rotation_opt_outs")
    op.drop_index("ix_rotation_opt_outs_rotation_block", table_name="rotation_opt_outs")
    op.drop_table("rotation_opt_outs")

    op.drop_index("ix_rotation_fill_requests_rotation_status", table_name="rotation_fill_requests")
    op.drop_index("ix_rotation_fill_requests_active_gap_end", table_name="rotation_fill_requests")
    op.drop_index("ix_rotation_fill_requests_active_target_block", table_name="rotation_fill_requests")
    op.drop_index("ix_rotation_fill_requests_next_ping", table_name="rotation_fill_requests")
    op.drop_index("uq_rotation_fill_requests_active_slot_holder", table_name="rotation_fill_requests")
    op.drop_table("rotation_fill_requests")

    op.drop_index("ix_rotation_checkins_shift_end", table_name="rotation_checkins")
    op.drop_index("ix_rotation_checkins_rotation_status", table_name="rotation_checkins")
    op.drop_index("ix_rotation_checkins_pinged_deadline", table_name="rotation_checkins")
    op.drop_index("uq_rotation_checkins_active_slot_start", table_name="rotation_checkins")
    op.drop_table("rotation_checkins")

    op.drop_index("ix_rotation_blocks_start", table_name="rotation_blocks")
    op.drop_index("ix_rotation_blocks_unconfirmed_start", table_name="rotation_blocks")
    op.drop_index("ix_rotation_blocks_user_start", table_name="rotation_blocks")
    op.drop_index("ix_rotation_blocks_rotation_start", table_name="rotation_blocks")
    op.drop_table("rotation_blocks")

    op.drop_index("ix_rot_slot_priorities_rot_user", table_name="rotation_slot_priorities")
    op.drop_table("rotation_slot_priorities")

    op.drop_index("uq_rotation_slots_rotation_seeded_user", table_name="rotation_slots")
    op.drop_index("ix_rotation_slots_team_order", table_name="rotation_slots")
    op.drop_index("uq_rotation_slots_team_name", table_name="rotation_slots")
    op.drop_table("rotation_slots")

    op.drop_index("ix_rotation_teams_rotation_order", table_name="rotation_teams")
    op.drop_index("uq_rotation_teams_rotation_name", table_name="rotation_teams")
    op.drop_table("rotation_teams")

    op.drop_index("ix_rotation_members_rotation_order", table_name="rotation_members")
    op.drop_index("ix_rotation_members_user_rotation", table_name="rotation_members")
    op.drop_table("rotation_members")

    op.drop_index("ix_rotation_leaders_rotation_order", table_name="rotation_leaders")
    op.drop_index("ix_rotation_leaders_user_rotation", table_name="rotation_leaders")
    op.drop_table("rotation_leaders")

    op.drop_index("ix_rotations_running_horizon", table_name="rotations")
    op.drop_index("ix_rotations_server_status", table_name="rotations")
    op.drop_index("uq_rotations_server_role_id", table_name="rotations")
    op.drop_table("rotations")


def upgrade() -> None:
    """Replace rotation v1 tables and decouple parties for rotation v2 (requires PostgreSQL 15+)."""
    if not context.is_offline_mode():
        validate_postgresql_server_version(op.get_bind().dialect)

    # Ensure btree_gist exists even if applied in an environment skipping earlier assumptions.
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")

    # Remove legacy v1 rotation party rows so their aliases, channels, and roles are not orphaned.
    op.execute("DELETE FROM parties WHERE party_kind = 'rotation'")

    _drop_v1_rotation_tables()

    op.drop_constraint("uq_parties_id_server_id_party_kind", "parties", type_="unique")
    op.drop_constraint(op.f("ck_parties_rotation_channel_required"), "parties", type_="check")
    op.drop_constraint(op.f("ck_parties_party_kind"), "parties", type_="check")
    op.drop_column("parties", "party_kind")

    _create_v2_rotation_tables()


def downgrade() -> None:
    """Revert rotation v2 cutover back to revision 0016's party-coupled rotation v1 schema."""
    _drop_v2_rotation_tables()

    op.add_column(
        "parties",
        sa.Column(
            "party_kind",
            sa.Enum("standard", "rotation", native_enum=False, create_constraint=False, length=32),
            server_default=sa.text("'standard'"),
            nullable=False,
        ),
    )
    op.create_check_constraint(
        op.f("ck_parties_party_kind"),
        "parties",
        "party_kind IN ('standard', 'rotation')",
    )
    op.create_check_constraint(
        op.f("ck_parties_rotation_channel_required"),
        "parties",
        "party_kind != 'rotation' OR channel_id IS NOT NULL",
    )
    op.create_unique_constraint(
        "uq_parties_id_server_id_party_kind",
        "parties",
        ["id", "server_id", "party_kind"],
    )

    _create_v1_rotation_tables()
