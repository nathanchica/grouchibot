"""Pure frozen dataclass DTOs for the rotation v2 data layer (zero ORM model imports)."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from data.common.validators import (
    ensure_utc_datetime,
    validate_non_negative_int,
    validate_positive_snowflake,
    validate_uuid,
    validate_visible_str,
)
from data.rotation_v2._invariants import (
    validate_block_source_and_state,
    validate_bool,
    validate_checkin_deadline,
    validate_enum_member,
    validate_fill_holder_reason,
    validate_positive_int,
    validate_seed_pair,
    validate_shift_window,
    validate_snowflake_tuple,
    validate_uuid_tuple,
)
from data.rotation_v2.constants import (
    MAX_STICKY_CLAIMABLE_GAPS,
    RotationAccess,
    RotationBlockSource,
    RotationBlockState,
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationOptOutReason,
    RotationPlaytimeEndReason,
    RotationStatus,
    RotationWakeKind,
)
from data.rotation_v2.grid import BLOCK_STEP, require_30m_grid


def _validate_typed_tuple[T](*, value: tuple[T, ...], item_type: type[T], field_name: str) -> None:
    if not isinstance(value, tuple):
        raise ValueError(f"{field_name} must be a tuple of {item_type.__name__} values")
    for item in value:
        if not isinstance(item, item_type):
            raise ValueError(f"{field_name} must contain only {item_type.__name__} values")


@dataclass(frozen=True, slots=True)
class RotationRecord:
    """Immutable snapshot of a rotation configuration and lifecycle row."""

    id: UUID
    server_id: int
    channel_id: int
    name: str
    alias: str
    access: RotationAccess
    description: str | None
    role_id: int | None
    status: RotationStatus
    horizon_end_utc: datetime | None
    sticky_message_id: int | None
    started_at: datetime | None
    created_by: int
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        validate_uuid(value=self.id, field_name="id")
        validate_positive_snowflake(value=self.server_id, field_name="server_id")
        validate_positive_snowflake(value=self.channel_id, field_name="channel_id")
        validate_positive_snowflake(value=self.created_by, field_name="created_by")
        if self.role_id is not None:
            validate_positive_snowflake(value=self.role_id, field_name="role_id")
        if self.sticky_message_id is not None:
            validate_positive_snowflake(value=self.sticky_message_id, field_name="sticky_message_id")
        validate_visible_str(value=self.name, field_name="name")
        validate_visible_str(value=self.alias, field_name="alias")
        if self.description is not None:
            validate_visible_str(value=self.description, field_name="description")
        validate_enum_member(value=self.access, enum_cls=RotationAccess, field_name="access")
        validate_enum_member(value=self.status, enum_cls=RotationStatus, field_name="status")
        if self.status is RotationStatus.STOPPED and self.horizon_end_utc is not None:
            raise ValueError("horizon_end_utc must be None when status is stopped")
        if self.status is RotationStatus.RUNNING and self.horizon_end_utc is None:
            raise ValueError("horizon_end_utc must be set when status is running")
        if self.status is RotationStatus.RUNNING and self.started_at is None:
            raise ValueError("started_at must be set when status is running")
        normalized_horizon = (
            require_30m_grid(value=self.horizon_end_utc, field_name="horizon_end_utc")
            if self.horizon_end_utc is not None
            else None
        )
        normalized_started = ensure_utc_datetime(self.started_at) if self.started_at is not None else None
        if (
            normalized_horizon is not None
            and normalized_started is not None
            and normalized_horizon <= normalized_started
        ):
            raise ValueError("horizon_end_utc must be after started_at")
        if normalized_horizon is not None:
            object.__setattr__(self, "horizon_end_utc", normalized_horizon)
        if normalized_started is not None:
            object.__setattr__(self, "started_at", normalized_started)
        object.__setattr__(self, "created_at", ensure_utc_datetime(self.created_at))
        object.__setattr__(self, "updated_at", ensure_utc_datetime(self.updated_at))


@dataclass(frozen=True, slots=True)
class RotationLeaderRecord:
    """Immutable snapshot of a rotation leader association."""

    rotation_id: UUID
    user_id: int
    promoted_at: datetime
    sort_order: int

    def __post_init__(self) -> None:
        validate_uuid(value=self.rotation_id, field_name="rotation_id")
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        validate_non_negative_int(value=self.sort_order, field_name="sort_order")
        object.__setattr__(self, "promoted_at", ensure_utc_datetime(self.promoted_at))


@dataclass(frozen=True, slots=True)
class RotationMemberRecord:
    """Immutable snapshot of a rotation roster membership."""

    rotation_id: UUID
    user_id: int
    joined_at: datetime
    sort_order: int

    def __post_init__(self) -> None:
        validate_uuid(value=self.rotation_id, field_name="rotation_id")
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        validate_non_negative_int(value=self.sort_order, field_name="sort_order")
        object.__setattr__(self, "joined_at", ensure_utc_datetime(self.joined_at))


@dataclass(frozen=True, slots=True)
class RotationTeamRecord:
    """Immutable snapshot of a named team inside a rotation."""

    id: UUID
    rotation_id: UUID
    name: str
    sort_order: int
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        validate_uuid(value=self.id, field_name="id")
        validate_uuid(value=self.rotation_id, field_name="rotation_id")
        validate_visible_str(value=self.name, field_name="name")
        validate_non_negative_int(value=self.sort_order, field_name="sort_order")
        object.__setattr__(self, "created_at", ensure_utc_datetime(self.created_at))
        object.__setattr__(self, "updated_at", ensure_utc_datetime(self.updated_at))


@dataclass(frozen=True, slots=True)
class RotationSlotRecord:
    """Immutable snapshot of a named map slot inside a rotation team."""

    id: UUID
    rotation_id: UUID
    team_id: UUID
    name: str
    sort_order: int
    seeded_user_id: int | None
    seeded_block_count: int | None
    priority_user_ids: tuple[int, ...]
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        validate_uuid(value=self.id, field_name="id")
        validate_uuid(value=self.rotation_id, field_name="rotation_id")
        validate_uuid(value=self.team_id, field_name="team_id")
        validate_visible_str(value=self.name, field_name="name")
        validate_non_negative_int(value=self.sort_order, field_name="sort_order")
        validate_seed_pair(seeded_user_id=self.seeded_user_id, seeded_block_count=self.seeded_block_count)
        validate_snowflake_tuple(value=self.priority_user_ids, field_name="priority_user_ids")
        object.__setattr__(self, "created_at", ensure_utc_datetime(self.created_at))
        object.__setattr__(self, "updated_at", ensure_utc_datetime(self.updated_at))


@dataclass(frozen=True, slots=True)
class RotationBlockRecord:
    """Immutable snapshot of one assigned 30-minute UTC rotation block."""

    slot_id: UUID
    block_start_utc: datetime
    rotation_id: UUID
    server_id: int
    user_id: int
    source: RotationBlockSource
    state: RotationBlockState
    starts_new_stint: bool
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        validate_uuid(value=self.slot_id, field_name="slot_id")
        validate_uuid(value=self.rotation_id, field_name="rotation_id")
        validate_positive_snowflake(value=self.server_id, field_name="server_id")
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        validate_block_source_and_state(source=self.source, state=self.state)
        validate_bool(value=self.starts_new_stint, field_name="starts_new_stint")
        object.__setattr__(
            self,
            "block_start_utc",
            require_30m_grid(value=self.block_start_utc, field_name="block_start_utc"),
        )
        object.__setattr__(self, "created_at", ensure_utc_datetime(self.created_at))
        object.__setattr__(self, "updated_at", ensure_utc_datetime(self.updated_at))

    @property
    def block_end_utc(self) -> datetime:
        """Returns the exclusive UTC end boundary for this 30-minute block."""
        return self.block_start_utc + BLOCK_STEP


@dataclass(frozen=True, slots=True)
class RotationShiftRun:
    """Contiguous derived same-state run of back-to-back 30-minute blocks for one player on one slot."""

    rotation_id: UUID
    slot_id: UUID
    user_id: int
    start_utc: datetime
    end_utc: datetime
    state: RotationBlockState
    sources: tuple[RotationBlockSource, ...]

    def __post_init__(self) -> None:
        validate_uuid(value=self.rotation_id, field_name="rotation_id")
        validate_uuid(value=self.slot_id, field_name="slot_id")
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        validate_enum_member(value=self.state, enum_cls=RotationBlockState, field_name="state")
        if not isinstance(self.sources, tuple) or not self.sources:
            raise ValueError("sources must be a non-empty tuple of RotationBlockSource values")
        for source in self.sources:
            validate_block_source_and_state(source=source, state=self.state)
        start_utc = require_30m_grid(value=self.start_utc, field_name="start_utc")
        end_utc = require_30m_grid(value=self.end_utc, field_name="end_utc")
        validate_shift_window(
            start_utc=start_utc,
            end_utc=end_utc,
            start_field="start_utc",
            end_field="end_utc",
        )
        object.__setattr__(self, "start_utc", start_utc)
        object.__setattr__(self, "end_utc", end_utc)

    @property
    def block_count(self) -> int:
        """Returns the number of 30-minute blocks covered by this contiguous run."""
        return int((self.end_utc - self.start_utc) // BLOCK_STEP)


@dataclass(frozen=True, slots=True)
class RotationCheckinRecord:
    """Immutable snapshot of a 2-stage shift check-in record."""

    id: UUID
    rotation_id: UUID
    slot_id: UUID
    user_id: int
    shift_start_utc: datetime
    shift_end_utc: datetime
    status: RotationCheckinStatus
    message_id: int | None
    pinged_at: datetime
    deadline_at: datetime
    resolved_at: datetime | None
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        validate_uuid(value=self.id, field_name="id")
        validate_uuid(value=self.rotation_id, field_name="rotation_id")
        validate_uuid(value=self.slot_id, field_name="slot_id")
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        if self.message_id is not None:
            validate_positive_snowflake(value=self.message_id, field_name="message_id")
        validate_enum_member(value=self.status, enum_cls=RotationCheckinStatus, field_name="status")
        shift_start = require_30m_grid(value=self.shift_start_utc, field_name="shift_start_utc")
        shift_end = require_30m_grid(value=self.shift_end_utc, field_name="shift_end_utc")
        validate_shift_window(start_utc=shift_start, end_utc=shift_end)
        pinged_at = ensure_utc_datetime(self.pinged_at)
        deadline_at = ensure_utc_datetime(self.deadline_at)
        validate_checkin_deadline(
            pinged_at=pinged_at,
            deadline_at=deadline_at,
            shift_start_utc=shift_start,
        )
        if self.status is RotationCheckinStatus.PINGED and self.resolved_at is not None:
            raise ValueError("resolved_at must be None while status is 'pinged'")
        if self.status is not RotationCheckinStatus.PINGED and self.resolved_at is None:
            raise ValueError("resolved_at must be set when status is terminal")
        object.__setattr__(self, "shift_start_utc", shift_start)
        object.__setattr__(self, "shift_end_utc", shift_end)
        object.__setattr__(self, "pinged_at", pinged_at)
        object.__setattr__(self, "deadline_at", deadline_at)
        if self.resolved_at is not None:
            object.__setattr__(self, "resolved_at", ensure_utc_datetime(self.resolved_at))
        object.__setattr__(self, "created_at", ensure_utc_datetime(self.created_at))
        object.__setattr__(self, "updated_at", ensure_utc_datetime(self.updated_at))


@dataclass(frozen=True, slots=True)
class RotationFillRequestRecord:
    """Immutable snapshot of a Needs Cover or OPEN gap fill request."""

    id: UUID
    rotation_id: UUID
    slot_id: UUID
    holder_user_id: int | None
    requested_by_user_id: int | None
    reason: RotationFillReason
    gap_start_utc: datetime
    gap_end_utc: datetime
    current_target_block_utc: datetime
    status: RotationFillStatus
    pinged_user_ids: tuple[int, ...]
    next_ping_at: datetime | None
    prompt_message_id: int | None
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        validate_uuid(value=self.id, field_name="id")
        validate_uuid(value=self.rotation_id, field_name="rotation_id")
        validate_uuid(value=self.slot_id, field_name="slot_id")
        if self.holder_user_id is not None:
            validate_positive_snowflake(value=self.holder_user_id, field_name="holder_user_id")
        if self.requested_by_user_id is not None:
            validate_positive_snowflake(value=self.requested_by_user_id, field_name="requested_by_user_id")
        if self.prompt_message_id is not None:
            validate_positive_snowflake(value=self.prompt_message_id, field_name="prompt_message_id")
        validate_snowflake_tuple(value=self.pinged_user_ids, field_name="pinged_user_ids")
        validate_enum_member(value=self.reason, enum_cls=RotationFillReason, field_name="reason")
        validate_enum_member(value=self.status, enum_cls=RotationFillStatus, field_name="status")
        validate_fill_holder_reason(holder_user_id=self.holder_user_id, reason=self.reason)
        if self.status is not RotationFillStatus.ACTIVE and self.next_ping_at is not None:
            raise ValueError("next_ping_at must be None when fill request is not active")
        gap_start = require_30m_grid(value=self.gap_start_utc, field_name="gap_start_utc")
        gap_end = require_30m_grid(value=self.gap_end_utc, field_name="gap_end_utc")
        target_block = require_30m_grid(value=self.current_target_block_utc, field_name="current_target_block_utc")
        if gap_end <= gap_start:
            raise ValueError("gap_end_utc must be after gap_start_utc")
        if not (gap_start <= target_block < gap_end):
            raise ValueError("current_target_block_utc must fall within [gap_start_utc, gap_end_utc)")
        object.__setattr__(self, "gap_start_utc", gap_start)
        object.__setattr__(self, "gap_end_utc", gap_end)
        object.__setattr__(self, "current_target_block_utc", target_block)
        if self.next_ping_at is not None:
            object.__setattr__(self, "next_ping_at", ensure_utc_datetime(self.next_ping_at))
        object.__setattr__(self, "created_at", ensure_utc_datetime(self.created_at))
        object.__setattr__(self, "updated_at", ensure_utc_datetime(self.updated_at))


@dataclass(frozen=True, slots=True)
class RotationOptOutRecord:
    """Immutable snapshot of a single-block player opt-out."""

    rotation_id: UUID
    user_id: int
    block_start_utc: datetime
    reason: RotationOptOutReason
    created_at: datetime

    def __post_init__(self) -> None:
        validate_uuid(value=self.rotation_id, field_name="rotation_id")
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        validate_enum_member(value=self.reason, enum_cls=RotationOptOutReason, field_name="reason")
        object.__setattr__(
            self,
            "block_start_utc",
            require_30m_grid(value=self.block_start_utc, field_name="block_start_utc"),
        )
        object.__setattr__(self, "created_at", ensure_utc_datetime(self.created_at))


@dataclass(frozen=True, slots=True)
class RotationPlaytimeSessionRecord:
    """Immutable snapshot of one second-accurate active playtime session."""

    id: UUID
    rotation_id: UUID
    server_id: int
    slot_id: UUID | None
    user_id: int
    started_at: datetime
    ended_at: datetime | None
    end_reason: RotationPlaytimeEndReason | None
    created_at: datetime

    def __post_init__(self) -> None:
        validate_uuid(value=self.id, field_name="id")
        validate_uuid(value=self.rotation_id, field_name="rotation_id")
        if self.slot_id is not None:
            validate_uuid(value=self.slot_id, field_name="slot_id")
        validate_positive_snowflake(value=self.server_id, field_name="server_id")
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        started_at = ensure_utc_datetime(self.started_at)
        if (self.ended_at is None) != (self.end_reason is None):
            raise ValueError("ended_at and end_reason must both be set or None")
        if self.ended_at is None and self.slot_id is None:
            raise ValueError("slot_id must be set while session is active")
        if self.end_reason is not None:
            validate_enum_member(value=self.end_reason, enum_cls=RotationPlaytimeEndReason, field_name="end_reason")
        if self.ended_at is not None:
            ended_at = ensure_utc_datetime(self.ended_at)
            if ended_at < started_at:
                raise ValueError("ended_at cannot be earlier than started_at")
            object.__setattr__(self, "ended_at", ended_at)
        object.__setattr__(self, "started_at", started_at)
        object.__setattr__(self, "created_at", ensure_utc_datetime(self.created_at))

    @property
    def is_active(self) -> bool:
        """Returns True when this session has not ended yet."""
        return self.ended_at is None

    def elapsed_seconds(self, *, as_of_utc: datetime) -> int:
        """Computes non-negative whole elapsed seconds up to `ended_at` (or `as_of_utc` if still active)."""
        effective_end = self.ended_at if self.ended_at is not None else ensure_utc_datetime(as_of_utc)
        if effective_end <= self.started_at:
            return 0
        return int((effective_end - self.started_at).total_seconds())


@dataclass(frozen=True, slots=True)
class RotationPlaytimeTotalRecord:
    """Immutable snapshot of a player's permanent cumulative seconds in a rotation."""

    rotation_id: UUID
    user_id: int
    total_seconds: int
    updated_at: datetime

    def __post_init__(self) -> None:
        validate_uuid(value=self.rotation_id, field_name="rotation_id")
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        validate_non_negative_int(value=self.total_seconds, field_name="total_seconds")
        object.__setattr__(self, "updated_at", ensure_utc_datetime(self.updated_at))


@dataclass(frozen=True, slots=True)
class RotationSlotSummary:
    """Compact display summary for a slot inside a rotation team."""

    slot_id: UUID
    team_id: UUID
    name: str
    sort_order: int
    seeded_user_id: int | None = None
    seeded_block_count: int | None = None
    priority_count: int = 0
    active_user_id: int | None = None
    active_state: RotationBlockState | None = None

    def __post_init__(self) -> None:
        validate_uuid(value=self.slot_id, field_name="slot_id")
        validate_uuid(value=self.team_id, field_name="team_id")
        validate_visible_str(value=self.name, field_name="name")
        validate_non_negative_int(value=self.sort_order, field_name="sort_order")
        validate_non_negative_int(value=self.priority_count, field_name="priority_count")
        validate_seed_pair(seeded_user_id=self.seeded_user_id, seeded_block_count=self.seeded_block_count)
        if (self.active_user_id is None) != (self.active_state is None):
            raise ValueError("active_user_id and active_state must both be set or None")
        if self.active_user_id is not None:
            validate_positive_snowflake(value=self.active_user_id, field_name="active_user_id")
        if self.active_state is not None:
            validate_enum_member(value=self.active_state, enum_cls=RotationBlockState, field_name="active_state")


@dataclass(frozen=True, slots=True)
class RotationTeamSummary:
    """Compact display summary for a team inside a rotation."""

    team_id: UUID
    name: str
    sort_order: int
    slot_count: int
    slots: tuple[RotationSlotSummary, ...] = ()
    seeded_slot_count: int = 0
    active_slot_count: int = 0

    def __post_init__(self) -> None:
        validate_uuid(value=self.team_id, field_name="team_id")
        validate_visible_str(value=self.name, field_name="name")
        validate_non_negative_int(value=self.sort_order, field_name="sort_order")
        validate_non_negative_int(value=self.slot_count, field_name="slot_count")
        validate_non_negative_int(value=self.seeded_slot_count, field_name="seeded_slot_count")
        validate_non_negative_int(value=self.active_slot_count, field_name="active_slot_count")
        _validate_typed_tuple(value=self.slots, item_type=RotationSlotSummary, field_name="slots")


@dataclass(frozen=True, slots=True)
class RotationSummary:
    """Full rotation overview projection for cards and command responses."""

    rotation: RotationRecord
    leader_ids: tuple[int, ...]
    member_count: int
    teams: tuple[RotationTeamSummary, ...] = ()
    is_member: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.rotation, RotationRecord):
            raise ValueError("rotation must be a RotationRecord instance")
        validate_snowflake_tuple(value=self.leader_ids, field_name="leader_ids")
        validate_non_negative_int(value=self.member_count, field_name="member_count")
        _validate_typed_tuple(value=self.teams, item_type=RotationTeamSummary, field_name="teams")
        validate_bool(value=self.is_member, field_name="is_member")

    @property
    def team_count(self) -> int:
        """Returns the number of configured teams."""
        return len(self.teams)

    @property
    def slot_count(self) -> int:
        """Returns the total number of configured slots across all teams."""
        return sum(team.slot_count for team in self.teams)


@dataclass(frozen=True, slots=True)
class RotationListEntry:
    """Compact rotation row used for paginated server lists."""

    rotation_id: UUID
    server_id: int
    channel_id: int
    name: str
    alias: str
    access: RotationAccess
    status: RotationStatus
    team_count: int
    slot_count: int
    member_count: int
    leader_ids: tuple[int, ...]

    def __post_init__(self) -> None:
        validate_uuid(value=self.rotation_id, field_name="rotation_id")
        validate_positive_snowflake(value=self.server_id, field_name="server_id")
        validate_positive_snowflake(value=self.channel_id, field_name="channel_id")
        validate_visible_str(value=self.name, field_name="name")
        validate_visible_str(value=self.alias, field_name="alias")
        validate_enum_member(value=self.access, enum_cls=RotationAccess, field_name="access")
        validate_enum_member(value=self.status, enum_cls=RotationStatus, field_name="status")
        validate_non_negative_int(value=self.team_count, field_name="team_count")
        validate_non_negative_int(value=self.slot_count, field_name="slot_count")
        validate_non_negative_int(value=self.member_count, field_name="member_count")
        validate_snowflake_tuple(value=self.leader_ids, field_name="leader_ids")


@dataclass(frozen=True, slots=True)
class RotationListPage:
    """Paginated slice of server rotations sorted by alias."""

    entries: tuple[RotationListEntry, ...]
    page: int
    page_size: int
    total_count: int
    total_pages: int

    def __post_init__(self) -> None:
        _validate_typed_tuple(value=self.entries, item_type=RotationListEntry, field_name="entries")
        validate_non_negative_int(value=self.page, field_name="page")
        validate_positive_int(value=self.page_size, field_name="page_size")
        validate_non_negative_int(value=self.total_count, field_name="total_count")
        validate_non_negative_int(value=self.total_pages, field_name="total_pages")


@dataclass(frozen=True, slots=True)
class RotationMembersPage:
    """Paginated slice of rotation roster members."""

    members: tuple[RotationMemberRecord, ...]
    page: int
    page_size: int
    total_count: int
    total_pages: int

    def __post_init__(self) -> None:
        _validate_typed_tuple(value=self.members, item_type=RotationMemberRecord, field_name="members")
        validate_non_negative_int(value=self.page, field_name="page")
        validate_positive_int(value=self.page_size, field_name="page_size")
        validate_non_negative_int(value=self.total_count, field_name="total_count")
        validate_non_negative_int(value=self.total_pages, field_name="total_pages")


@dataclass(frozen=True, slots=True)
class RotationTeamAutocompleteEntry:
    """Lightweight team projection for channel-scoped autocomplete."""

    team_id: UUID
    name: str
    sort_order: int

    def __post_init__(self) -> None:
        validate_uuid(value=self.team_id, field_name="team_id")
        validate_visible_str(value=self.name, field_name="name")
        validate_non_negative_int(value=self.sort_order, field_name="sort_order")


@dataclass(frozen=True, slots=True)
class RotationSlotAutocompleteEntry:
    """Lightweight slot projection for channel-scoped autocomplete."""

    slot_id: UUID
    team_id: UUID
    team_name: str
    slot_name: str
    team_sort_order: int
    slot_sort_order: int

    def __post_init__(self) -> None:
        validate_uuid(value=self.slot_id, field_name="slot_id")
        validate_uuid(value=self.team_id, field_name="team_id")
        validate_visible_str(value=self.team_name, field_name="team_name")
        validate_visible_str(value=self.slot_name, field_name="slot_name")
        validate_non_negative_int(value=self.team_sort_order, field_name="team_sort_order")
        validate_non_negative_int(value=self.slot_sort_order, field_name="slot_sort_order")


@dataclass(frozen=True, slots=True)
class UserRotationMembershipRef:
    """Cross-server reference to a rotation where a user belongs or holds future blocks."""

    server_id: int
    rotation_id: UUID
    status: RotationStatus
    is_roster_member: bool
    has_active_or_future_blocks: bool

    def __post_init__(self) -> None:
        validate_positive_snowflake(value=self.server_id, field_name="server_id")
        validate_uuid(value=self.rotation_id, field_name="rotation_id")
        validate_enum_member(value=self.status, enum_cls=RotationStatus, field_name="status")
        validate_bool(value=self.is_roster_member, field_name="is_roster_member")
        validate_bool(value=self.has_active_or_future_blocks, field_name="has_active_or_future_blocks")


@dataclass(frozen=True, slots=True)
class RunningRotationRef:
    """Lightweight reference to a running rotation ordered by start time."""

    rotation_id: UUID
    server_id: int
    channel_id: int
    alias: str
    horizon_end_utc: datetime
    sticky_message_id: int | None
    started_at: datetime

    def __post_init__(self) -> None:
        validate_uuid(value=self.rotation_id, field_name="rotation_id")
        validate_positive_snowflake(value=self.server_id, field_name="server_id")
        validate_positive_snowflake(value=self.channel_id, field_name="channel_id")
        validate_visible_str(value=self.alias, field_name="alias")
        if self.sticky_message_id is not None:
            validate_positive_snowflake(value=self.sticky_message_id, field_name="sticky_message_id")
        normalized_horizon = require_30m_grid(value=self.horizon_end_utc, field_name="horizon_end_utc")
        normalized_started = ensure_utc_datetime(self.started_at)
        if normalized_horizon <= normalized_started:
            raise ValueError("horizon_end_utc must be after started_at")
        object.__setattr__(self, "horizon_end_utc", normalized_horizon)
        object.__setattr__(self, "started_at", normalized_started)


@dataclass(frozen=True, slots=True)
class RotationSchedulingSnapshot:
    """Batch-loaded snapshot used by the 30-minute auto-scheduler."""

    rotation: RotationRecord
    teams: tuple[RotationTeamRecord, ...]
    slots: tuple[RotationSlotRecord, ...]
    members: tuple[RotationMemberRecord, ...]
    rotation_blocks: tuple[RotationBlockRecord, ...] = ()
    other_running_server_blocks: tuple[RotationBlockRecord, ...] = ()
    opt_outs: tuple[RotationOptOutRecord, ...] = ()
    rolling_7d_playtime_seconds: tuple[tuple[int, int], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.rotation, RotationRecord):
            raise ValueError("rotation must be a RotationRecord instance")
        _validate_typed_tuple(value=self.teams, item_type=RotationTeamRecord, field_name="teams")
        _validate_typed_tuple(value=self.slots, item_type=RotationSlotRecord, field_name="slots")
        _validate_typed_tuple(value=self.members, item_type=RotationMemberRecord, field_name="members")
        _validate_typed_tuple(
            value=self.rotation_blocks,
            item_type=RotationBlockRecord,
            field_name="rotation_blocks",
        )
        _validate_typed_tuple(
            value=self.other_running_server_blocks,
            item_type=RotationBlockRecord,
            field_name="other_running_server_blocks",
        )
        _validate_typed_tuple(value=self.opt_outs, item_type=RotationOptOutRecord, field_name="opt_outs")
        if not isinstance(self.rolling_7d_playtime_seconds, tuple):
            raise ValueError("rolling_7d_playtime_seconds must be a tuple of (user_id, seconds) pairs")
        seen_playtime_user_ids: set[int] = set()
        for entry in self.rolling_7d_playtime_seconds:
            if not isinstance(entry, tuple) or len(entry) != 2:
                raise ValueError("rolling_7d_playtime_seconds entries must be (user_id, seconds) 2-tuples")
            user_id, seconds = entry
            validate_positive_snowflake(value=user_id, field_name="rolling_7d_playtime_seconds.user_id")
            validate_non_negative_int(value=seconds, field_name="rolling_7d_playtime_seconds.seconds")
            if user_id in seen_playtime_user_ids:
                raise ValueError(f"Duplicate user_id '{user_id}' in rolling_7d_playtime_seconds")
            seen_playtime_user_ids.add(user_id)


@dataclass(frozen=True, slots=True)
class ClaimableGapDescriptor:
    """Summary of one active or imminent OPEN or Needs Cover gap for a sticky board."""

    slot_id: UUID
    team_name: str
    slot_name: str
    gap_start_utc: datetime
    gap_end_utc: datetime
    is_needs_cover: bool = False
    fill_request_id: UUID | None = None

    def __post_init__(self) -> None:
        validate_uuid(value=self.slot_id, field_name="slot_id")
        if self.fill_request_id is not None:
            validate_uuid(value=self.fill_request_id, field_name="fill_request_id")
        validate_visible_str(value=self.team_name, field_name="team_name")
        validate_visible_str(value=self.slot_name, field_name="slot_name")
        validate_bool(value=self.is_needs_cover, field_name="is_needs_cover")
        gap_start = require_30m_grid(value=self.gap_start_utc, field_name="gap_start_utc")
        gap_end = require_30m_grid(value=self.gap_end_utc, field_name="gap_end_utc")
        if gap_end <= gap_start:
            raise ValueError("gap_end_utc must be after gap_start_utc")
        object.__setattr__(self, "gap_start_utc", gap_start)
        object.__setattr__(self, "gap_end_utc", gap_end)


@dataclass(frozen=True, slots=True)
class CachedRotationChannelBinding:
    """Authoritative in-memory binding from a Discord channel to a rotation."""

    server_id: int
    channel_id: int
    rotation_id: UUID
    alias: str
    status: RotationStatus

    def __post_init__(self) -> None:
        validate_positive_snowflake(value=self.server_id, field_name="server_id")
        validate_positive_snowflake(value=self.channel_id, field_name="channel_id")
        validate_uuid(value=self.rotation_id, field_name="rotation_id")
        validate_visible_str(value=self.alias, field_name="alias")
        validate_enum_member(value=self.status, enum_cls=RotationStatus, field_name="status")

    @property
    def is_running(self) -> bool:
        """Returns True when the bound rotation is currently running."""
        return self.status is RotationStatus.RUNNING


@dataclass(frozen=True, slots=True)
class StickyChannelState:
    """In-memory state tracking a running rotation channel's bottom sticky claim board."""

    server_id: int
    channel_id: int
    rotation_id: UUID
    sticky_message_id: int
    last_seen_message_id: int
    claimable_gaps: tuple[ClaimableGapDescriptor, ...] = ()
    has_multiple_teams: bool = False

    def __post_init__(self) -> None:
        validate_positive_snowflake(value=self.server_id, field_name="server_id")
        validate_positive_snowflake(value=self.channel_id, field_name="channel_id")
        validate_uuid(value=self.rotation_id, field_name="rotation_id")
        validate_positive_snowflake(value=self.sticky_message_id, field_name="sticky_message_id")
        validate_positive_snowflake(value=self.last_seen_message_id, field_name="last_seen_message_id")
        _validate_typed_tuple(
            value=self.claimable_gaps,
            item_type=ClaimableGapDescriptor,
            field_name="claimable_gaps",
        )
        if len(self.claimable_gaps) > MAX_STICKY_CLAIMABLE_GAPS:
            raise ValueError(f"claimable_gaps cannot exceed {MAX_STICKY_CLAIMABLE_GAPS} entries")
        validate_bool(value=self.has_multiple_teams, field_name="has_multiple_teams")


@dataclass(frozen=True, slots=True)
class NextWakeDescriptor:
    """Earliest pending scheduler wake returned from persisted rotation state."""

    wake_kind: RotationWakeKind
    wake_at_utc: datetime
    rotation_id: UUID | None = None
    target_id: UUID | None = None

    def __post_init__(self) -> None:
        validate_enum_member(value=self.wake_kind, enum_cls=RotationWakeKind, field_name="wake_kind")
        if self.rotation_id is not None:
            validate_uuid(value=self.rotation_id, field_name="rotation_id")
        if self.target_id is not None:
            validate_uuid(value=self.target_id, field_name="target_id")
        object.__setattr__(self, "wake_at_utc", ensure_utc_datetime(self.wake_at_utc))


@dataclass(frozen=True, slots=True)
class RotationPruneResult:
    """Row counts removed by historical rotation v2 pruning."""

    deleted_blocks_count: int = 0
    deleted_checkins_count: int = 0
    deleted_fill_requests_count: int = 0
    deleted_opt_outs_count: int = 0
    deleted_playtime_sessions_count: int = 0

    def __post_init__(self) -> None:
        validate_non_negative_int(value=self.deleted_blocks_count, field_name="deleted_blocks_count")
        validate_non_negative_int(value=self.deleted_checkins_count, field_name="deleted_checkins_count")
        validate_non_negative_int(value=self.deleted_fill_requests_count, field_name="deleted_fill_requests_count")
        validate_non_negative_int(value=self.deleted_opt_outs_count, field_name="deleted_opt_outs_count")
        validate_non_negative_int(
            value=self.deleted_playtime_sessions_count,
            field_name="deleted_playtime_sessions_count",
        )


@dataclass(frozen=True, slots=True)
class RotationBlockWrite:
    """Immutable descriptor for inserting or replacing one 30-minute block."""

    slot_id: UUID
    block_start_utc: datetime
    user_id: int
    source: RotationBlockSource
    state: RotationBlockState
    starts_new_stint: bool = False

    def __post_init__(self) -> None:
        validate_uuid(value=self.slot_id, field_name="slot_id")
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        validate_block_source_and_state(source=self.source, state=self.state)
        validate_bool(value=self.starts_new_stint, field_name="starts_new_stint")
        object.__setattr__(
            self,
            "block_start_utc",
            require_30m_grid(value=self.block_start_utc, field_name="block_start_utc"),
        )


@dataclass(frozen=True, slots=True)
class RotationOptOutWrite:
    """Immutable descriptor for recording a single-block opt-out."""

    rotation_id: UUID
    user_id: int
    block_start_utc: datetime
    reason: RotationOptOutReason

    def __post_init__(self) -> None:
        validate_uuid(value=self.rotation_id, field_name="rotation_id")
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        validate_enum_member(value=self.reason, enum_cls=RotationOptOutReason, field_name="reason")
        object.__setattr__(
            self,
            "block_start_utc",
            require_30m_grid(value=self.block_start_utc, field_name="block_start_utc"),
        )


@dataclass(frozen=True, slots=True)
class RosterBatchResult:
    """Outcome of adding or removing a batch of leader or roster user IDs."""

    rotation_id: UUID
    changed_user_ids: tuple[int, ...]
    skipped_user_ids: tuple[int, ...]

    def __post_init__(self) -> None:
        validate_uuid(value=self.rotation_id, field_name="rotation_id")
        validate_snowflake_tuple(value=self.changed_user_ids, field_name="changed_user_ids")
        validate_snowflake_tuple(value=self.skipped_user_ids, field_name="skipped_user_ids")
        if set(self.changed_user_ids) & set(self.skipped_user_ids):
            raise ValueError("changed_user_ids and skipped_user_ids must be disjoint")


@dataclass(frozen=True, slots=True)
class RemoveMemberResult:
    """Outcome of removing a roster member along with cleaned-up dependent state."""

    rotation_id: UUID
    user_id: int
    removed: bool
    priorities_deleted: int = 0
    cleared_seed_slot_ids: tuple[UUID, ...] = ()
    vacated_blocks: tuple[RotationBlockRecord, ...] = ()

    def __post_init__(self) -> None:
        validate_uuid(value=self.rotation_id, field_name="rotation_id")
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        validate_bool(value=self.removed, field_name="removed")
        validate_non_negative_int(value=self.priorities_deleted, field_name="priorities_deleted")
        validate_uuid_tuple(value=self.cleared_seed_slot_ids, field_name="cleared_seed_slot_ids")
        _validate_typed_tuple(
            value=self.vacated_blocks,
            item_type=RotationBlockRecord,
            field_name="vacated_blocks",
        )
