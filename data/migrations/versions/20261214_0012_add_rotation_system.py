"""Add rotation system tables and party_kind discriminator.

Requires PostgreSQL 15 or newer because `rotation_fill_requests` uses
column-scoped `ON DELETE SET NULL (shift_id)`.

Revision ID: 0012_add_rotation_system
Revises: 0011_party_channel_id
Create Date: 2026-12-14
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects import postgresql

from data.client import validate_postgresql_server_version

revision: str = "0012_add_rotation_system"
down_revision: str | Sequence[str] | None = "0011_party_channel_id"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes for revision 0012_add_rotation_system (requires PostgreSQL 15+)."""
    # Check server version before running DDL when connected to a live database.
    if not context.is_offline_mode():
        validate_postgresql_server_version(op.get_bind().dialect)

    # Enable btree_gist so PostgreSQL can enforce time-range overlap rules with equality keys.
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")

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
    # Expose (id, server_id, party_kind) so rotations can enforce matching server and rotation kind in PostgreSQL.
    op.create_unique_constraint(
        "uq_parties_id_server_id_party_kind",
        "parties",
        ["id", "server_id", "party_kind"],
    )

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
        # Column-scoped SET NULL (shift_id) requires PostgreSQL 15+ so deleting a shift leaves
        # rotation_id and slot_id intact.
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


def downgrade() -> None:
    """Revert schema changes for revision 0012_add_rotation_system."""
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

    op.drop_constraint("uq_parties_id_server_id_party_kind", "parties", type_="unique")
    op.drop_constraint(op.f("ck_parties_rotation_channel_required"), "parties", type_="check")
    op.drop_constraint(op.f("ck_parties_party_kind"), "parties", type_="check")
    op.drop_column("parties", "party_kind")
    # Leave btree_gist installed in downgrade because PostgreSQL extensions may be shared.
