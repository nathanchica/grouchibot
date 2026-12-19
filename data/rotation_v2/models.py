"""Standalone SQLAlchemy 2.0 ORM models for rotation v2 (isolated on `RotationV2Base`).

Models use the final production table names but stay isolated from `data.common.models.Base`
until the cutover Alembic migration is added, keeping existing metadata parity tests green.
"""

from datetime import datetime
from typing import ClassVar
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Connection,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    MetaData,
    PrimaryKeyConstraint,
    SmallInteger,
    String,
    UniqueConstraint,
    event,
    func,
    text,
)
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.dialects.postgresql import ARRAY, ExcludeConstraint
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from data.client import validate_postgresql_server_version
from data.common.models import (
    POSTGRES_NAMING_CONVENTION,
    CreatedAtMixin,
    OptionalSnowflake,
    Snowflake,
    TimestampMixin,
    UTCDateTime,
    str_enum_column,
)
from data.rotation_v2.constants import (
    MAX_SHIFT_BLOCKS,
    MAX_SHIFT_DURATION_HOURS,
    ROTATION_ALIAS_MAX_LENGTH,
    ROTATION_ALIAS_PATTERN,
    ROTATION_DESCRIPTION_MAX_LENGTH,
    ROTATION_NAME_MAX_LENGTH,
    ROTATION_SLOT_NAME_MAX_LENGTH,
    ROTATION_TEAM_NAME_MAX_LENGTH,
    RotationAccess,
    RotationBlockSource,
    RotationBlockState,
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationOptOutReason,
    RotationPlaytimeEndReason,
    RotationStatus,
)


def _grid_30m_check_sql(*, column_name: str) -> str:
    """Builds a PostgreSQL CHECK expression enforcing exact UTC `:00` or `:30` alignment."""
    utc_expr = f"{column_name} AT TIME ZONE 'UTC'"
    return f"date_trunc('minute', {utc_expr}) = ({utc_expr}) AND EXTRACT(MINUTE FROM {utc_expr}) IN (0, 30)"


class RotationV2Base(DeclarativeBase):
    """Temporary isolated DeclarativeBase for rotation v2 until the cutover migration lands."""

    metadata = MetaData(naming_convention=POSTGRES_NAMING_CONVENTION)
    type_annotation_map: ClassVar[dict[type[object], object]] = {
        datetime: UTCDateTime(),
        UUID: PG_UUID(as_uuid=True),
    }

    def __repr__(self) -> str:
        """Formats loaded primary key attributes without triggering lazy loads."""
        mapper = sa_inspect(self).mapper
        pk_parts: list[str] = []
        for column in mapper.primary_key:
            attr_key = mapper.get_property_by_column(column).key
            if attr_key in self.__dict__:
                pk_parts.append(f"{attr_key}={self.__dict__[attr_key]!r}")
        if not pk_parts:
            return f"<{type(self).__name__} (transient)>"
        return f"<{type(self).__name__} {', '.join(pk_parts)}>"


@event.listens_for(RotationV2Base.metadata, "before_create")
def _validate_postgresql_version_before_create(
    target: MetaData,
    connection: Connection,
    **kwargs: object,
) -> None:
    """Blocks metadata-driven table creation on PostgreSQL servers older than version 15."""
    # Column-scoped ON DELETE SET NULL (slot_id) on rotation_playtime_sessions requires PostgreSQL 15+.
    validate_postgresql_server_version(connection.dialect)


class Rotation(TimestampMixin, RotationV2Base):
    """Standalone channel-bound rotation schedule (decoupled from `parties`)."""

    __tablename__ = "rotations"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    server_id: Mapped[Snowflake]
    channel_id: Mapped[Snowflake]
    name: Mapped[str] = mapped_column(String(ROTATION_NAME_MAX_LENGTH), nullable=False)
    # Binary "C" collation ensures consistent ASCII lowercase ordering and prefix scans.
    alias: Mapped[str] = mapped_column(String(ROTATION_ALIAS_MAX_LENGTH, collation="C"), nullable=False)
    access: Mapped[RotationAccess] = mapped_column(
        str_enum_column(RotationAccess, constraint_name="access"),
        nullable=False,
        default=RotationAccess.PUBLIC,
        server_default=text(f"'{RotationAccess.PUBLIC.value}'"),
    )
    description: Mapped[str | None] = mapped_column(
        String(ROTATION_DESCRIPTION_MAX_LENGTH),
        nullable=True,
        default=None,
    )
    role_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    status: Mapped[RotationStatus] = mapped_column(
        str_enum_column(RotationStatus, constraint_name="status"),
        nullable=False,
        default=RotationStatus.STOPPED,
        server_default=text(f"'{RotationStatus.STOPPED.value}'"),
    )
    # Exclusive upper bound of the populated rolling 30-minute block horizon (`NULL` when stopped).
    horizon_end_utc: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)
    sticky_message_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)
    created_by: Mapped[Snowflake]

    leaders: Mapped[list["RotationLeader"]] = relationship(
        back_populates="rotation",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by="[RotationLeader.promoted_at, RotationLeader.sort_order, RotationLeader.user_id]",
    )
    members: Mapped[list["RotationMember"]] = relationship(
        back_populates="rotation",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by="[RotationMember.joined_at, RotationMember.sort_order, RotationMember.user_id]",
    )
    teams: Mapped[list["RotationTeam"]] = relationship(
        back_populates="rotation",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by="[RotationTeam.sort_order, RotationTeam.id]",
    )

    __table_args__ = (
        # Lets child tables verify matching (rotation_id, server_id) in PostgreSQL.
        UniqueConstraint("id", "server_id", name="uq_rotations_id_server_id"),
        # Rotation aliases, bound channels, and roles are scoped to `rotations` only (independent of `parties`).
        UniqueConstraint("server_id", "alias", name="uq_rotations_server_id_alias"),
        UniqueConstraint("server_id", "channel_id", name="uq_rotations_server_id_channel_id"),
        CheckConstraint("server_id > 0", name="server_id_positive"),
        CheckConstraint("channel_id > 0", name="channel_id_positive"),
        CheckConstraint("created_by > 0", name="created_by_positive"),
        CheckConstraint("role_id IS NULL OR role_id > 0", name="role_id_positive"),
        CheckConstraint("sticky_message_id IS NULL OR sticky_message_id > 0", name="sticky_message_id_positive"),
        CheckConstraint("name ~ '[^[:space:]]'", name="name_nonempty"),
        CheckConstraint(f"alias ~ '{ROTATION_ALIAS_PATTERN}'", name="alias_format"),
        CheckConstraint("description IS NULL OR description ~ '[^[:space:]]'", name="description_nonempty"),
        # Stopped rotations have no horizon; running rotations must always track a 30m-aligned horizon.
        CheckConstraint(
            "(status = 'stopped' AND horizon_end_utc IS NULL) OR (status = 'running' AND horizon_end_utc IS NOT NULL)",
            name="horizon_status",
        ),
        CheckConstraint(
            "status != 'running' OR started_at IS NOT NULL",
            name="running_started_at",
        ),
        CheckConstraint(
            "horizon_end_utc IS NULL OR started_at IS NULL OR horizon_end_utc > started_at",
            name="horizon_after_started",
        ),
        CheckConstraint(
            f"horizon_end_utc IS NULL OR ({_grid_30m_check_sql(column_name='horizon_end_utc')})",
            name="horizon_30m_grid",
        ),
        Index(
            "uq_rotations_server_role_id",
            "server_id",
            "role_id",
            unique=True,
            postgresql_where=text("role_id IS NOT NULL"),
        ),
        Index("ix_rotations_server_status", "server_id", "status"),
        Index(
            "ix_rotations_running_horizon",
            "horizon_end_utc",
            postgresql_where=text("status = 'running'"),
        ),
    )


class RotationLeader(RotationV2Base):
    """Rotation leader association (independent of playing roster membership)."""

    __tablename__ = "rotation_leaders"

    rotation_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("rotations.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    promoted_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, server_default=func.now())
    sort_order: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False)

    rotation: Mapped["Rotation"] = relationship(back_populates="leaders", lazy="raise")

    __table_args__ = (
        CheckConstraint("user_id > 0", name="user_id_positive"),
        Index("ix_rotation_leaders_user_rotation", "user_id", "rotation_id"),
        Index("ix_rotation_leaders_rotation_order", "rotation_id", "promoted_at", "sort_order", "user_id"),
    )


class RotationMember(RotationV2Base):
    """Roster member participating in auto-scheduling, check-ins, and claiming."""

    __tablename__ = "rotation_members"

    rotation_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("rotations.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    joined_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, server_default=func.now())
    # Monotonic join sequence used as the final deterministic tie-breaker in candidate ranking.
    sort_order: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False)

    rotation: Mapped["Rotation"] = relationship(back_populates="members", lazy="raise")

    __table_args__ = (
        CheckConstraint("user_id > 0", name="user_id_positive"),
        Index("ix_rotation_members_user_rotation", "user_id", "rotation_id"),
        Index("ix_rotation_members_rotation_order", "rotation_id", "joined_at", "sort_order", "user_id"),
    )


class RotationTeam(TimestampMixin, RotationV2Base):
    """Named group of map slots inside a rotation (for example, `ch19` or `Team 1`)."""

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
        UniqueConstraint("rotation_id", "id", name="uq_rotation_teams_rotation_id_id"),
        CheckConstraint("name ~ '[^[:space:]]'", name="name_nonempty"),
        Index("uq_rotation_teams_rotation_name", "rotation_id", func.lower(name), unique=True),
        Index("ix_rotation_teams_rotation_order", "rotation_id", "sort_order", "id"),
    )


class RotationSlot(TimestampMixin, RotationV2Base):
    """Named map position belonging to a rotation team."""

    __tablename__ = "rotation_slots"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    rotation_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    team_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(ROTATION_SLOT_NAME_MAX_LENGTH), nullable=False)
    sort_order: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False)
    # Pre-start seed assignment consumed when a stopped rotation starts (defaults to 1 block when created).
    # Intentionally has no FK to rotation_members because seeded_block_count must clear atomically with it,
    # and PostgreSQL column-scoped ON DELETE SET NULL would violate seeded_pair_valid.
    seeded_user_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    seeded_block_count: Mapped[int | None] = mapped_column(SmallInteger, nullable=True, default=None)

    team: Mapped["RotationTeam"] = relationship(back_populates="slots", lazy="raise")
    priorities: Mapped[list["RotationSlotPriority"]] = relationship(
        back_populates="slot",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by="[RotationSlotPriority.added_at, RotationSlotPriority.user_id]",
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["rotation_id", "team_id"],
            ["rotation_teams.rotation_id", "rotation_teams.id"],
            name="fk_rotation_slots_rotation_team",
            ondelete="CASCADE",
        ),
        UniqueConstraint("rotation_id", "id", name="uq_rotation_slots_rotation_id_id"),
        CheckConstraint("name ~ '[^[:space:]]'", name="name_nonempty"),
        # Seeded user and block count must either both be empty or form a valid 1..36 block seed.
        CheckConstraint(
            "(seeded_user_id IS NULL AND seeded_block_count IS NULL) OR "
            f"(seeded_user_id IS NOT NULL AND seeded_user_id > 0 AND seeded_block_count IS NOT NULL "
            f"AND seeded_block_count >= 1 AND seeded_block_count <= {MAX_SHIFT_BLOCKS})",
            name="seeded_pair_valid",
        ),
        Index("uq_rotation_slots_team_name", "team_id", func.lower(name), unique=True),
        Index("ix_rotation_slots_team_order", "team_id", "sort_order", "id"),
        Index(
            "uq_rotation_slots_rotation_seeded_user",
            "rotation_id",
            "seeded_user_id",
            unique=True,
            postgresql_where=text("seeded_user_id IS NOT NULL"),
        ),
    )


class RotationSlotPriority(RotationV2Base):
    """Roster member prioritized when filling open blocks on a specific slot."""

    __tablename__ = "rotation_slot_priorities"

    slot_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    # Denormalized rotation_id lets composite FKs enforce roster membership and auto-cleanup on removal.
    rotation_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    added_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, server_default=func.now())

    slot: Mapped["RotationSlot"] = relationship(back_populates="priorities", lazy="raise")

    __table_args__ = (
        ForeignKeyConstraint(
            ["rotation_id", "slot_id"],
            ["rotation_slots.rotation_id", "rotation_slots.id"],
            name="fk_rotation_slot_priorities_rotation_slot",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["rotation_id", "user_id"],
            ["rotation_members.rotation_id", "rotation_members.user_id"],
            name="fk_rotation_slot_priorities_rotation_member",
            ondelete="CASCADE",
        ),
        CheckConstraint("user_id > 0", name="user_id_positive"),
        Index("ix_rot_slot_priorities_rot_user", "rotation_id", "user_id"),
    )


class RotationBlock(TimestampMixin, RotationV2Base):
    """Single assigned 30-minute UTC block (`:00` or `:30`); OPEN blocks have no row."""

    __tablename__ = "rotation_blocks"

    slot_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    block_start_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    rotation_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    # Denormalized server_id enables B-tree server-wide non-overlap without btree_gist.
    server_id: Mapped[Snowflake]
    user_id: Mapped[Snowflake]
    source: Mapped[RotationBlockSource] = mapped_column(
        str_enum_column(RotationBlockSource, constraint_name="source"),
        nullable=False,
    )
    state: Mapped[RotationBlockState] = mapped_column(
        str_enum_column(RotationBlockState, constraint_name="state"),
        nullable=False,
    )
    # Marks an explicit new stint (such as claiming block 37 to reset the 18-hour counter).
    starts_new_stint: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )

    __table_args__ = (
        # Non-deferrable PK and user uniqueness allow PostgreSQL INSERT ... ON CONFLICT DO UPDATE;
        # swaps delete affected/displaced rows and insert the swapped rows inside one transaction.
        PrimaryKeyConstraint(
            "slot_id",
            "block_start_utc",
            name="pk_rotation_blocks",
        ),
        UniqueConstraint(
            "server_id",
            "user_id",
            "block_start_utc",
            name="uq_rotation_blocks_server_user_block",
        ),
        ForeignKeyConstraint(
            ["rotation_id", "server_id"],
            ["rotations.id", "rotations.server_id"],
            name="fk_rotation_blocks_rotation_server",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["rotation_id", "slot_id"],
            ["rotation_slots.rotation_id", "rotation_slots.id"],
            name="fk_rotation_blocks_rotation_slot",
            ondelete="CASCADE",
        ),
        CheckConstraint("server_id > 0", name="server_id_positive"),
        CheckConstraint("user_id > 0", name="user_id_positive"),
        CheckConstraint(_grid_30m_check_sql(column_name="block_start_utc"), name="block_start_30m_grid"),
        # Claimed and pre-seeded blocks are locked immediately and never start unconfirmed.
        CheckConstraint("source NOT IN ('claim', 'seed') OR state != 'unconfirmed'", name="claim_seed_confirmed"),
        Index("ix_rotation_blocks_rotation_start", "rotation_id", "block_start_utc"),
        Index("ix_rotation_blocks_rotation_user_start", "rotation_id", "user_id", "block_start_utc"),
        Index("ix_rotation_blocks_user_start", "user_id", "block_start_utc"),
        Index(
            "ix_rotation_blocks_unconfirmed_start",
            "block_start_utc",
            postgresql_where=text("state = 'unconfirmed'"),
        ),
        Index(
            "ix_rotation_blocks_needs_cover_start",
            "block_start_utc",
            postgresql_where=text("state = 'needs_cover'"),
        ),
        Index("ix_rotation_blocks_start", "block_start_utc"),
    )


class RotationCheckin(TimestampMixin, RotationV2Base):
    """Tracks one 2-stage check-in prompt per continuous upcoming shift."""

    __tablename__ = "rotation_checkins"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    rotation_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    slot_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    user_id: Mapped[Snowflake]
    shift_start_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    shift_end_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    status: Mapped[RotationCheckinStatus] = mapped_column(
        str_enum_column(RotationCheckinStatus, constraint_name="status"),
        nullable=False,
        default=RotationCheckinStatus.PINGED,
        server_default=text(f"'{RotationCheckinStatus.PINGED.value}'"),
    )
    message_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    pinged_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    deadline_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)

    __table_args__ = (
        ForeignKeyConstraint(
            ["rotation_id", "slot_id"],
            ["rotation_slots.rotation_id", "rotation_slots.id"],
            name="fk_rotation_checkins_rotation_slot",
            ondelete="CASCADE",
        ),
        CheckConstraint("user_id > 0", name="user_id_positive"),
        CheckConstraint("message_id IS NULL OR message_id > 0", name="message_id_positive"),
        CheckConstraint(_grid_30m_check_sql(column_name="shift_start_utc"), name="shift_start_30m_grid"),
        CheckConstraint(_grid_30m_check_sql(column_name="shift_end_utc"), name="shift_end_30m_grid"),
        CheckConstraint(
            "shift_end_utc > shift_start_utc "
            f"AND shift_end_utc <= shift_start_utc + interval '{MAX_SHIFT_DURATION_HOURS} hours'",
            name="shift_window_valid",
        ),
        # Check-ins are strictly pre-start prompts and cannot expire after the shift begins.
        CheckConstraint(
            "deadline_at >= pinged_at AND deadline_at <= shift_start_utc",
            name="deadline_window_valid",
        ),
        # Only active 'pinged' check-ins leave resolved_at NULL; terminal states must record when they closed.
        CheckConstraint(
            "(status = 'pinged' AND resolved_at IS NULL) OR (status != 'pinged' AND resolved_at IS NOT NULL)",
            name="resolved_status_valid",
        ),
        Index(
            "uq_rotation_checkins_active_slot_start",
            "slot_id",
            "shift_start_utc",
            unique=True,
            postgresql_where=text("status = 'pinged'"),
        ),
        Index(
            "ix_rotation_checkins_pinged_deadline",
            "deadline_at",
            postgresql_where=text("status = 'pinged'"),
        ),
        Index("ix_rotation_checkins_rotation_status", "rotation_id", "status"),
        Index("ix_rotation_checkins_shift_end", "shift_end_utc"),
    )


class RotationFillRequest(TimestampMixin, RotationV2Base):
    """Tracks cover searches and rolling batch pings for Needs Cover or OPEN gaps."""

    __tablename__ = "rotation_fill_requests"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    rotation_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    slot_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    # Set when an active holder requested cover; NULL when filling an OPEN gap.
    holder_user_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    requested_by_user_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    reason: Mapped[RotationFillReason] = mapped_column(
        str_enum_column(RotationFillReason, constraint_name="reason"),
        nullable=False,
    )
    gap_start_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    gap_end_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    # Tracks which 30-minute block is currently used to filter candidate availability during rolling cover.
    current_target_block_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    status: Mapped[RotationFillStatus] = mapped_column(
        str_enum_column(RotationFillStatus, constraint_name="status"),
        nullable=False,
        default=RotationFillStatus.ACTIVE,
        server_default=text(f"'{RotationFillStatus.ACTIVE.value}'"),
    )
    pinged_user_ids: Mapped[list[int]] = mapped_column(
        ARRAY(BigInteger),
        nullable=False,
        default=list,
        server_default=text("'{}'"),
    )
    next_ping_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)
    prompt_message_id: Mapped[OptionalSnowflake] = mapped_column(default=None)

    __table_args__ = (
        ForeignKeyConstraint(
            ["rotation_id", "slot_id"],
            ["rotation_slots.rotation_id", "rotation_slots.id"],
            name="fk_rotation_fill_requests_rotation_slot",
            ondelete="CASCADE",
        ),
        CheckConstraint("holder_user_id IS NULL OR holder_user_id > 0", name="holder_user_id_positive"),
        CheckConstraint(
            "requested_by_user_id IS NULL OR requested_by_user_id > 0",
            name="requested_by_positive",
        ),
        CheckConstraint("prompt_message_id IS NULL OR prompt_message_id > 0", name="prompt_msg_id_positive"),
        CheckConstraint(_grid_30m_check_sql(column_name="gap_start_utc"), name="gap_start_30m_grid"),
        CheckConstraint(_grid_30m_check_sql(column_name="gap_end_utc"), name="gap_end_30m_grid"),
        CheckConstraint(_grid_30m_check_sql(column_name="current_target_block_utc"), name="current_target_30m"),
        CheckConstraint("gap_end_utc > gap_start_utc", name="gap_end_after_start"),
        CheckConstraint(
            "current_target_block_utc >= gap_start_utc AND current_target_block_utc < gap_end_utc",
            name="current_target_in_gap",
        ),
        # One-way check: active cover sets holder_user_id (Needs Cover), while pre-start imminent
        # cover intentionally leaves holder_user_id NULL to open an OPEN gap directly.
        CheckConstraint(
            "holder_user_id IS NULL OR reason = 'cover_requested'",
            name="holder_only_for_cover",
        ),
        # Closed fill requests must not retain stale ping wake timestamps.
        CheckConstraint(
            "status = 'active' OR next_ping_at IS NULL",
            name="closed_no_next_ping",
        ),
        # Prevent overlapping active fill requests on the same slot while allowing adjacent gaps.
        # Requires PostgreSQL btree_gist (already enabled in migration 0012).
        ExcludeConstraint(
            ("slot_id", "="),
            (func.tstzrange(gap_start_utc, gap_end_utc, "[)"), "&&"),
            name="excl_rotation_fill_requests_active_slot_gap",
            using="gist",
            where=text("status = 'active'"),
        ),
        # At most one active holder-backed Needs Cover search can exist per slot at once.
        Index(
            "uq_rotation_fill_requests_active_slot_holder",
            "slot_id",
            unique=True,
            postgresql_where=text("status = 'active' AND holder_user_id IS NOT NULL"),
        ),
        Index(
            "ix_rotation_fill_requests_next_ping",
            "next_ping_at",
            postgresql_where=text("status = 'active' AND next_ping_at IS NOT NULL"),
        ),
        Index(
            "ix_rotation_fill_requests_active_target_block",
            "current_target_block_utc",
            postgresql_where=text("status = 'active'"),
        ),
        Index(
            "ix_rotation_fill_requests_active_gap_end",
            "gap_end_utc",
            postgresql_where=text("status = 'active'"),
        ),
        Index("ix_rotation_fill_requests_rotation_status", "rotation_id", "status"),
    )


class RotationOptOut(CreatedAtMixin, RotationV2Base):
    """Discrete per-block opt-out preventing auto-scheduling and cover pings."""

    __tablename__ = "rotation_opt_outs"

    rotation_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("rotations.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    block_start_utc: Mapped[datetime] = mapped_column(UTCDateTime(), primary_key=True)
    reason: Mapped[RotationOptOutReason] = mapped_column(
        str_enum_column(RotationOptOutReason, constraint_name="reason"),
        nullable=False,
    )

    __table_args__ = (
        CheckConstraint("user_id > 0", name="user_id_positive"),
        CheckConstraint(_grid_30m_check_sql(column_name="block_start_utc"), name="block_start_30m_grid"),
        Index("ix_rotation_opt_outs_rotation_block", "rotation_id", "block_start_utc"),
        Index("ix_rotation_opt_outs_block_start", "block_start_utc"),
    )


class RotationPlaytimeSession(CreatedAtMixin, RotationV2Base):
    """Second-accurate active playtime stint for 7-day fairness ranking and audit history."""

    __tablename__ = "rotation_playtime_sessions"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    rotation_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    server_id: Mapped[Snowflake]
    # Nullable so deleting a slot preserves historical 7-day fairness seconds via SET NULL (slot_id).
    slot_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True, default=None)
    user_id: Mapped[Snowflake]
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)
    end_reason: Mapped[RotationPlaytimeEndReason | None] = mapped_column(
        str_enum_column(RotationPlaytimeEndReason, constraint_name="end_reason"),
        nullable=True,
        default=None,
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["rotation_id", "server_id"],
            ["rotations.id", "rotations.server_id"],
            name="fk_rotation_playtime_sessions_rotation_server",
            ondelete="CASCADE",
        ),
        # Column-scoped SET NULL (slot_id) requires PostgreSQL 15+ so rotation_id stays intact.
        ForeignKeyConstraint(
            ["rotation_id", "slot_id"],
            ["rotation_slots.rotation_id", "rotation_slots.id"],
            name="fk_rotation_playtime_sessions_rotation_slot",
            ondelete="SET NULL (slot_id)",
        ),
        CheckConstraint("server_id > 0", name="server_id_positive"),
        CheckConstraint("user_id > 0", name="user_id_positive"),
        CheckConstraint("ended_at IS NULL OR ended_at >= started_at", name="ended_after_start"),
        CheckConstraint(
            "(ended_at IS NULL AND end_reason IS NULL) OR (ended_at IS NOT NULL AND end_reason IS NOT NULL)",
            name="end_reason_consistency",
        ),
        # Prevents deleting a slot while its playtime session is still open and creating a slotless active row.
        # Note: PostgreSQL cascades rotations -> rotation_teams -> rotation_slots -> ON DELETE SET NULL (slot_id)
        # before cascading rotations -> DELETE on rotation_playtime_sessions, so callers deleting a rotation,
        # team, or slot must close or delete any active playtime sessions on affected slots first.
        CheckConstraint(
            "ended_at IS NOT NULL OR slot_id IS NOT NULL",
            name="active_session_has_slot",
        ),
        # At most one open playtime session per slot and per player across the entire server.
        Index(
            "uq_rotation_playtime_sessions_active_slot",
            "slot_id",
            unique=True,
            postgresql_where=text("ended_at IS NULL AND slot_id IS NOT NULL"),
        ),
        Index(
            "uq_rotation_playtime_sessions_active_server_user",
            "server_id",
            "user_id",
            unique=True,
            postgresql_where=text("ended_at IS NULL"),
        ),
        Index("ix_rotation_playtime_sessions_rot_user_ended", "rotation_id", "user_id", "ended_at"),
        Index(
            "ix_rotation_playtime_sessions_ended_closed",
            "ended_at",
            postgresql_where=text("ended_at IS NOT NULL"),
        ),
    )


class RotationPlaytimeTotal(RotationV2Base):
    """Permanent cumulative playtime seconds per player per rotation."""

    __tablename__ = "rotation_playtime_totals"

    rotation_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("rotations.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    total_seconds: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=text("'0'"),
    )
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint("user_id > 0", name="user_id_positive"),
        CheckConstraint("total_seconds >= 0", name="total_seconds_nonnegative"),
        Index(
            "ix_rot_playtime_totals_rot_seconds",
            "rotation_id",
            total_seconds.desc(),
            "user_id",
        ),
    )
