from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, ExcludeConstraint
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from data.common.models import (
    Base,
    CreatedAtMixin,
    OptionalSnowflake,
    Snowflake,
    TimestampMixin,
    UTCDateTime,
    str_enum_column,
)
from data.party.constants import PartyKind
from data.party.models import Party
from data.rotation.constants import (
    MAX_SHIFT_DURATION_HOURS,
    MAX_SHIFT_DURATION_SECONDS,
    ROTATION_SLOT_NAME_MAX_LENGTH,
    ROTATION_TEAM_NAME_MAX_LENGTH,
    SHIFT_STEP_SECONDS,
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationOptOutReason,
    RotationShiftSource,
    RotationStatus,
)


class Rotation(TimestampMixin, Base):
    """Rotation schedule state paired 1:1 with a `parties` row via shared `id`."""

    __tablename__ = "rotations"

    # Shares primary key with `parties.id`, which stores server alias, channel, role, leaders, and roster members.
    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    server_id: Mapped[Snowflake]
    # Fixed to 'rotation' so the composite foreign key below prevents linking a rotation to a standard party.
    party_kind: Mapped[PartyKind] = mapped_column(
        str_enum_column(PartyKind, create_constraint=False),
        nullable=False,
        default=PartyKind.ROTATION,
        server_default=text(f"'{PartyKind.ROTATION.value}'"),
    )
    status: Mapped[RotationStatus] = mapped_column(
        str_enum_column(RotationStatus, constraint_name="status"),
        nullable=False,
        default=RotationStatus.STOPPED,
        server_default=text(f"'{RotationStatus.STOPPED.value}'"),
    )
    # Exclusive end time of the materialized rolling schedule window (`NULL` while stopped).
    horizon_end_utc: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)
    sticky_message_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)

    party: Mapped[Party] = relationship(lazy="raise")
    teams: Mapped[list["RotationTeam"]] = relationship(
        back_populates="rotation",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by="[RotationTeam.sort_order, RotationTeam.id]",
    )

    __table_args__ = (
        # Ties each rotation row to a matching party row with the same server_id and party_kind = 'rotation'.
        ForeignKeyConstraint(
            ["id", "server_id", "party_kind"],
            ["parties.id", "parties.server_id", "parties.party_kind"],
            name="fk_rotations_party_server_kind",
            ondelete="CASCADE",
        ),
        # Lets child tables like rotation_shifts verify both rotation_id and server_id match this parent row.
        UniqueConstraint("id", "server_id", name="uq_rotations_id_server_id"),
        CheckConstraint(f"party_kind = '{PartyKind.ROTATION.value}'", name="party_kind"),
        CheckConstraint("server_id > 0", name="server_id_positive"),
        CheckConstraint("sticky_message_id IS NULL OR sticky_message_id > 0", name="sticky_message_id_positive"),
        # Stopped rotations must have no schedule horizon; running rotations must always have one.
        CheckConstraint(
            "(status = 'stopped' AND horizon_end_utc IS NULL) OR (status = 'running' AND horizon_end_utc IS NOT NULL)",
            name="horizon_status",
        ),
        Index("ix_rotations_server_status", "server_id", "status"),
        Index(
            "ix_rotations_running_horizon",
            "horizon_end_utc",
            postgresql_where=text("status = 'running'"),
        ),
    )


class RotationTeam(TimestampMixin, Base):
    """Named team inside a rotation (for example, one in-game party channel)."""

    __tablename__ = "rotation_teams"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    rotation_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("rotations.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(ROTATION_TEAM_NAME_MAX_LENGTH), nullable=False)
    sort_order: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False)

    rotation: Mapped["Rotation"] = relationship(back_populates="teams", lazy="raise")
    slots: Mapped[list["RotationSlot"]] = relationship(
        back_populates="team",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by="[RotationSlot.sort_order, RotationSlot.id]",
    )

    __table_args__ = (
        # Lets rotation_slots verify that a slot's rotation_id matches its team's rotation_id.
        UniqueConstraint("rotation_id", "id", name="uq_rotation_teams_rotation_id_id"),
        CheckConstraint("name ~ '[^[:space:]]'", name="name_nonempty"),
        # Keep team names unique within a rotation regardless of upper/lower case.
        Index("uq_rotation_teams_rotation_name", "rotation_id", func.lower(name), unique=True),
        Index("ix_rotation_teams_rotation_order", "rotation_id", "sort_order", "id"),
    )


class RotationSlot(TimestampMixin, Base):
    """Named map position belonging to a rotation team."""

    __tablename__ = "rotation_slots"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    # Stored on the slot and tied to the parent team so shifts and fill requests cannot mix rotations.
    rotation_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    team_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(ROTATION_SLOT_NAME_MAX_LENGTH), nullable=False)
    sort_order: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False)
    # Optional pre-start player assignment applied when a stopped rotation starts.
    seeded_user_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    seeded_duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)

    team: Mapped["RotationTeam"] = relationship(back_populates="slots", lazy="raise")
    priorities: Mapped[list["RotationSlotPriority"]] = relationship(
        back_populates="slot",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by="[RotationSlotPriority.added_at, RotationSlotPriority.user_id]",
    )

    __table_args__ = (
        # Ensures rotation_id always matches the owning team's rotation_id.
        ForeignKeyConstraint(
            ["rotation_id", "team_id"],
            ["rotation_teams.rotation_id", "rotation_teams.id"],
            name="fk_rotation_slots_rotation_team",
            ondelete="CASCADE",
        ),
        # Exposes (rotation_id, id) so shifts and fill requests can guarantee a slot belongs to the same rotation.
        UniqueConstraint("rotation_id", "id", name="uq_rotation_slots_rotation_id_id"),
        CheckConstraint("name ~ '[^[:space:]]'", name="name_nonempty"),
        CheckConstraint("seeded_user_id IS NULL OR seeded_user_id > 0", name="seeded_user_id_positive"),
        # Pre-start seed duration requires a seeded user and must be a 30-minute multiple up to 18 hours.
        CheckConstraint(
            "seeded_duration_seconds IS NULL OR "
            "(seeded_user_id IS NOT NULL AND seeded_duration_seconds > 0 "
            f"AND seeded_duration_seconds <= {MAX_SHIFT_DURATION_SECONDS} "
            f"AND mod(seeded_duration_seconds, {SHIFT_STEP_SECONDS}) = 0)",
            name="seeded_duration_valid",
        ),
        # Keep slot names unique within a team regardless of upper/lower case.
        Index("uq_rotation_slots_team_name", "team_id", func.lower(name), unique=True),
        Index("ix_rotation_slots_team_order", "team_id", "sort_order", "id"),
    )

    @property
    def priority_user_ids(self) -> list[int]:
        """Returns priority user IDs for this slot in loaded addition order."""
        return [priority.user_id for priority in self.priorities]


class RotationSlotPriority(Base):
    """Roster member prioritized for automatic assignment to a specific slot."""

    __tablename__ = "rotation_slot_priorities"

    slot_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("rotation_slots.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    added_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        server_default=func.now(),
    )

    slot: Mapped["RotationSlot"] = relationship(back_populates="priorities", lazy="raise")

    __table_args__ = (CheckConstraint("user_id > 0", name="user_id_positive"),)


class RotationShift(TimestampMixin, Base):
    """Continuous scheduled shift interval [start_utc, end_utc) for a player in a slot."""

    __tablename__ = "rotation_shifts"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    rotation_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    slot_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    # Denormalized server ID lets PostgreSQL enforce server-wide non-overlap across all rotations.
    server_id: Mapped[Snowflake]
    user_id: Mapped[Snowflake]
    start_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    end_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    source: Mapped[RotationShiftSource] = mapped_column(
        str_enum_column(RotationShiftSource, constraint_name="source"),
        nullable=False,
    )
    checkin_status: Mapped[RotationCheckinStatus] = mapped_column(
        str_enum_column(RotationCheckinStatus, constraint_name="checkin_status"),
        nullable=False,
    )
    checkin_message_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    checkin_pinged_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)

    __table_args__ = (
        # Keeps server_id locked to the parent rotation's server_id so server-wide overlap checks stay accurate.
        ForeignKeyConstraint(
            ["rotation_id", "server_id"],
            ["rotations.id", "rotations.server_id"],
            name="fk_rotation_shifts_rotation_server",
            ondelete="CASCADE",
        ),
        # Prevents placing a slot from one rotation into another rotation's shift.
        ForeignKeyConstraint(
            ["rotation_id", "slot_id"],
            ["rotation_slots.rotation_id", "rotation_slots.id"],
            name="fk_rotation_shifts_rotation_slot",
            ondelete="CASCADE",
        ),
        # Lets fill requests enforce that any linked shift belongs to the same rotation and slot.
        UniqueConstraint("rotation_id", "slot_id", "id", name="uq_rotation_shifts_rotation_id_slot_id_id"),
        CheckConstraint("server_id > 0", name="server_id_positive"),
        CheckConstraint("user_id > 0", name="user_id_positive"),
        CheckConstraint(
            f"end_utc > start_utc AND end_utc <= start_utc + interval '{MAX_SHIFT_DURATION_HOURS} hours'",
            name="max_duration",
        ),
        CheckConstraint("checkin_message_id IS NULL OR checkin_message_id > 0", name="checkin_message_id_positive"),
        # Prevent two shifts on the same slot from overlapping in time.
        ExcludeConstraint(
            ("slot_id", "="),
            (func.tstzrange(start_utc, end_utc, "[)"), "&&"),
            name="excl_rotation_shifts_slot_time",
            using="gist",
            deferrable=True,
            initially="IMMEDIATE",
        ),
        # Prevent one player from holding overlapping shifts across any rotation in the same server.
        ExcludeConstraint(
            ("server_id", "="),
            ("user_id", "="),
            (func.tstzrange(start_utc, end_utc, "[)"), "&&"),
            name="excl_rotation_shifts_server_user_time",
            using="gist",
            deferrable=True,
            initially="IMMEDIATE",
        ),
        Index("ix_rotation_shifts_slot_start_end", "slot_id", "start_utc", "end_utc"),
        Index("ix_rotation_shifts_rotation_end_start", "rotation_id", "end_utc", "start_utc"),
        Index(
            "ix_rotation_shifts_pending_start",
            "start_utc",
            postgresql_where=text("checkin_status = 'pending'"),
        ),
        Index(
            "ix_rotation_shifts_pinged_start",
            "checkin_pinged_at",
            "start_utc",
            postgresql_where=text("checkin_status = 'pinged'"),
        ),
        Index(
            "ix_rotation_shifts_seeking_fill_start",
            "start_utc",
            postgresql_where=text("checkin_status = 'seeking_fill'"),
        ),
        Index("ix_rotation_shifts_end_utc", "end_utc"),
    )


class RotationFillRequest(TimestampMixin, Base):
    """Tracks cover searches and escalation ping batches for uncovered or vacated shift gaps."""

    __tablename__ = "rotation_fill_requests"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    rotation_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    slot_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    shift_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True, default=None)
    requested_by_user_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    reason: Mapped[RotationFillReason] = mapped_column(
        str_enum_column(RotationFillReason, constraint_name="reason"),
        nullable=False,
    )
    gap_start_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    gap_end_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    status: Mapped[RotationFillStatus] = mapped_column(
        str_enum_column(RotationFillStatus, constraint_name="status"),
        nullable=False,
    )
    pinged_user_ids: Mapped[list[int]] = mapped_column(
        ARRAY(BigInteger),
        nullable=False,
        default=list,
        server_default=text("'{}'"),
    )
    next_escalation_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)
    prompt_message_id: Mapped[OptionalSnowflake] = mapped_column(default=None)

    __table_args__ = (
        # Guarantees the fill request's slot belongs to the same rotation.
        ForeignKeyConstraint(
            ["rotation_id", "slot_id"],
            ["rotation_slots.rotation_id", "rotation_slots.id"],
            name="fk_rotation_fill_requests_rotation_slot",
            ondelete="CASCADE",
        ),
        # Ensures a linked shift belongs to this exact rotation and slot.
        # Column-scoped SET NULL (shift_id) requires PostgreSQL 15+ so deleting a shift clears only shift_id.
        ForeignKeyConstraint(
            ["rotation_id", "slot_id", "shift_id"],
            ["rotation_shifts.rotation_id", "rotation_shifts.slot_id", "rotation_shifts.id"],
            name="fk_rotation_fill_requests_shift",
            ondelete="SET NULL (shift_id)",
        ),
        CheckConstraint(
            "requested_by_user_id IS NULL OR requested_by_user_id > 0",
            name="requested_by_user_id_positive",
        ),
        CheckConstraint("gap_end_utc > gap_start_utc", name="gap_end_after_start"),
        CheckConstraint("prompt_message_id IS NULL OR prompt_message_id > 0", name="prompt_message_id_positive"),
        Index(
            "ix_rotation_fill_requests_next_escalation",
            "next_escalation_at",
            postgresql_where=text("status = 'active' AND next_escalation_at IS NOT NULL"),
        ),
        Index(
            "ix_rotation_fill_requests_active_gap_end",
            "gap_end_utc",
            postgresql_where=text("status = 'active'"),
        ),
        # At most one active fill request may be linked to a given shift at a time.
        Index(
            "uq_rotation_fill_requests_active_shift",
            "shift_id",
            unique=True,
            postgresql_where=text("status = 'active' AND shift_id IS NOT NULL"),
        ),
        Index("ix_rotation_fill_requests_rotation_status", "rotation_id", "status"),
    )


class RotationOptOut(CreatedAtMixin, Base):
    """Records windows where a player should not be auto-scheduled or pinged for a rotation."""

    __tablename__ = "rotation_opt_outs"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    rotation_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("rotations.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[Snowflake]
    start_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    end_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    reason: Mapped[RotationOptOutReason] = mapped_column(
        str_enum_column(RotationOptOutReason, constraint_name="reason"),
        nullable=False,
    )

    __table_args__ = (
        CheckConstraint("user_id > 0", name="user_id_positive"),
        CheckConstraint("end_utc > start_utc", name="end_after_start"),
        Index("ix_rotation_opt_outs_rotation_user_end", "rotation_id", "user_id", "end_utc"),
        Index("ix_rotation_opt_outs_end_utc", "end_utc"),
    )
