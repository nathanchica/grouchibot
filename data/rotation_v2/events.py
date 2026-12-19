"""Frozen domain state-transition events and wake descriptors for rotation v2."""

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
    validate_bool,
    validate_checkin_deadline,
    validate_enum_member,
    validate_fill_holder_reason,
    validate_shift_window,
    validate_snowflake_tuple,
    validate_uuid_tuple,
)
from data.rotation_v2.constants import (
    RotationBlockSource,
    RotationBlockVacateReason,
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationMemberRemoveReason,
    RotationPlaytimeEndReason,
    RotationStopReason,
    RotationWakeKind,
)
from data.rotation_v2.grid import require_30m_grid


def _normalize_utc_field(*, obj: object, field_name: str, value: datetime) -> None:
    object.__setattr__(obj, field_name, ensure_utc_datetime(value))


def _normalize_optional_utc_field(*, obj: object, field_name: str, value: datetime | None) -> None:
    if value is not None:
        object.__setattr__(obj, field_name, ensure_utc_datetime(value))


def _normalize_grid_30m_field(*, obj: object, field_name: str, value: datetime) -> datetime:
    normalized = require_30m_grid(value=value, field_name=field_name)
    object.__setattr__(obj, field_name, normalized)
    return normalized


def _normalize_grid_30m_tuple(
    *,
    obj: object,
    field_name: str,
    values: tuple[datetime, ...],
    non_empty: bool = False,
) -> None:
    if not isinstance(values, tuple):
        raise ValueError(f"{field_name} must be a tuple of datetimes")
    if non_empty and not values:
        raise ValueError(f"{field_name} must contain at least one block start timestamp")
    object.__setattr__(
        obj,
        field_name,
        tuple(require_30m_grid(value=ts, field_name=field_name) for ts in values),
    )


def _validate_event_base(*, obj: object, rotation_id: UUID, server_id: int, occurred_at: datetime) -> None:
    validate_uuid(value=rotation_id, field_name="rotation_id")
    validate_positive_snowflake(value=server_id, field_name="server_id")
    _normalize_utc_field(obj=obj, field_name="occurred_at", value=occurred_at)


@dataclass(frozen=True, slots=True)
class RotationCreatedEvent:
    """Emitted after a new rotation and default `Team 1` are persisted."""

    rotation_id: UUID
    server_id: int
    channel_id: int
    alias: str
    created_by: int
    occurred_at: datetime

    def __post_init__(self) -> None:
        _validate_event_base(
            obj=self,
            rotation_id=self.rotation_id,
            server_id=self.server_id,
            occurred_at=self.occurred_at,
        )
        validate_positive_snowflake(value=self.channel_id, field_name="channel_id")
        validate_visible_str(value=self.alias, field_name="alias")
        validate_positive_snowflake(value=self.created_by, field_name="created_by")


@dataclass(frozen=True, slots=True)
class RotationUpdatedEvent:
    """Emitted after rotation metadata or channel binding changes."""

    rotation_id: UUID
    server_id: int
    channel_id: int
    previous_channel_id: int | None
    alias: str
    previous_alias: str | None
    occurred_at: datetime

    def __post_init__(self) -> None:
        _validate_event_base(
            obj=self,
            rotation_id=self.rotation_id,
            server_id=self.server_id,
            occurred_at=self.occurred_at,
        )
        validate_positive_snowflake(value=self.channel_id, field_name="channel_id")
        if self.previous_channel_id is not None:
            validate_positive_snowflake(value=self.previous_channel_id, field_name="previous_channel_id")
        validate_visible_str(value=self.alias, field_name="alias")
        if self.previous_alias is not None:
            validate_visible_str(value=self.previous_alias, field_name="previous_alias")


@dataclass(frozen=True, slots=True)
class RotationDeletedEvent:
    """Emitted after a rotation is permanently deleted."""

    rotation_id: UUID
    server_id: int
    channel_id: int
    alias: str
    role_id: int | None
    previous_sticky_message_id: int | None
    occurred_at: datetime

    def __post_init__(self) -> None:
        _validate_event_base(
            obj=self,
            rotation_id=self.rotation_id,
            server_id=self.server_id,
            occurred_at=self.occurred_at,
        )
        validate_positive_snowflake(value=self.channel_id, field_name="channel_id")
        validate_visible_str(value=self.alias, field_name="alias")
        if self.role_id is not None:
            validate_positive_snowflake(value=self.role_id, field_name="role_id")
        if self.previous_sticky_message_id is not None:
            validate_positive_snowflake(
                value=self.previous_sticky_message_id,
                field_name="previous_sticky_message_id",
            )


@dataclass(frozen=True, slots=True)
class RotationStartedEvent:
    """Emitted when a rotation transitions from stopped to running."""

    rotation_id: UUID
    server_id: int
    channel_id: int
    horizon_end_utc: datetime
    applied_seed_slot_ids: tuple[UUID, ...]
    skipped_seed_slot_ids: tuple[UUID, ...]
    occurred_at: datetime

    def __post_init__(self) -> None:
        _validate_event_base(
            obj=self,
            rotation_id=self.rotation_id,
            server_id=self.server_id,
            occurred_at=self.occurred_at,
        )
        validate_positive_snowflake(value=self.channel_id, field_name="channel_id")
        validate_uuid_tuple(value=self.applied_seed_slot_ids, field_name="applied_seed_slot_ids")
        validate_uuid_tuple(value=self.skipped_seed_slot_ids, field_name="skipped_seed_slot_ids")
        if set(self.applied_seed_slot_ids) & set(self.skipped_seed_slot_ids):
            raise ValueError("applied_seed_slot_ids and skipped_seed_slot_ids must be disjoint")
        horizon = _normalize_grid_30m_field(obj=self, field_name="horizon_end_utc", value=self.horizon_end_utc)
        if horizon <= self.occurred_at:
            raise ValueError("horizon_end_utc must be after occurred_at")


@dataclass(frozen=True, slots=True)
class RotationStoppedEvent:
    """Emitted when a rotation stops manually or due to channel safety checks."""

    rotation_id: UUID
    server_id: int
    channel_id: int
    reason: RotationStopReason
    cancelled_checkin_ids: tuple[UUID, ...]
    cancelled_fill_request_ids: tuple[UUID, ...]
    previous_sticky_message_id: int | None
    occurred_at: datetime

    def __post_init__(self) -> None:
        _validate_event_base(
            obj=self,
            rotation_id=self.rotation_id,
            server_id=self.server_id,
            occurred_at=self.occurred_at,
        )
        validate_positive_snowflake(value=self.channel_id, field_name="channel_id")
        validate_enum_member(value=self.reason, enum_cls=RotationStopReason, field_name="reason")
        validate_uuid_tuple(value=self.cancelled_checkin_ids, field_name="cancelled_checkin_ids")
        validate_uuid_tuple(value=self.cancelled_fill_request_ids, field_name="cancelled_fill_request_ids")
        if self.previous_sticky_message_id is not None:
            validate_positive_snowflake(
                value=self.previous_sticky_message_id,
                field_name="previous_sticky_message_id",
            )


@dataclass(frozen=True, slots=True)
class RotationMemberRemovedEvent:
    """Emitted after a player leaves or is removed from a rotation roster."""

    rotation_id: UUID
    server_id: int
    user_id: int
    reason: RotationMemberRemoveReason
    priorities_deleted: int
    cleared_seed_slot_ids: tuple[UUID, ...]
    vacated_block_starts_utc: tuple[datetime, ...]
    occurred_at: datetime

    def __post_init__(self) -> None:
        _validate_event_base(
            obj=self,
            rotation_id=self.rotation_id,
            server_id=self.server_id,
            occurred_at=self.occurred_at,
        )
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        validate_enum_member(value=self.reason, enum_cls=RotationMemberRemoveReason, field_name="reason")
        validate_non_negative_int(value=self.priorities_deleted, field_name="priorities_deleted")
        validate_uuid_tuple(value=self.cleared_seed_slot_ids, field_name="cleared_seed_slot_ids")
        _normalize_grid_30m_tuple(
            obj=self,
            field_name="vacated_block_starts_utc",
            values=self.vacated_block_starts_utc,
        )


@dataclass(frozen=True, slots=True)
class BlocksAssignedEvent:
    """Emitted when one or more 30-minute blocks are assigned on a slot."""

    rotation_id: UUID
    server_id: int
    slot_id: UUID
    user_id: int
    source: RotationBlockSource
    block_starts_utc: tuple[datetime, ...]
    displaced_user_ids: tuple[int, ...]
    occurred_at: datetime

    def __post_init__(self) -> None:
        _validate_event_base(
            obj=self,
            rotation_id=self.rotation_id,
            server_id=self.server_id,
            occurred_at=self.occurred_at,
        )
        validate_uuid(value=self.slot_id, field_name="slot_id")
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        validate_enum_member(value=self.source, enum_cls=RotationBlockSource, field_name="source")
        validate_snowflake_tuple(value=self.displaced_user_ids, field_name="displaced_user_ids")
        _normalize_grid_30m_tuple(
            obj=self,
            field_name="block_starts_utc",
            values=self.block_starts_utc,
            non_empty=True,
        )


@dataclass(frozen=True, slots=True)
class BlocksVacatedEvent:
    """Emitted when one or more 30-minute blocks are freed on a slot."""

    rotation_id: UUID
    server_id: int
    slot_id: UUID
    previous_user_id: int
    block_starts_utc: tuple[datetime, ...]
    reason: RotationBlockVacateReason
    occurred_at: datetime

    def __post_init__(self) -> None:
        _validate_event_base(
            obj=self,
            rotation_id=self.rotation_id,
            server_id=self.server_id,
            occurred_at=self.occurred_at,
        )
        validate_uuid(value=self.slot_id, field_name="slot_id")
        validate_positive_snowflake(value=self.previous_user_id, field_name="previous_user_id")
        validate_enum_member(value=self.reason, enum_cls=RotationBlockVacateReason, field_name="reason")
        _normalize_grid_30m_tuple(
            obj=self,
            field_name="block_starts_utc",
            values=self.block_starts_utc,
            non_empty=True,
        )


@dataclass(frozen=True, slots=True)
class SlotsSwappedEvent:
    """Emitted when active holders swap positions between two slots."""

    rotation_id: UUID
    server_id: int
    slot_a_id: UUID
    slot_b_id: UUID
    moved_from_a_user_id: int | None
    moved_from_b_user_id: int | None
    displaced_user_ids: tuple[int, ...]
    occurred_at: datetime

    def __post_init__(self) -> None:
        _validate_event_base(
            obj=self,
            rotation_id=self.rotation_id,
            server_id=self.server_id,
            occurred_at=self.occurred_at,
        )
        validate_uuid(value=self.slot_a_id, field_name="slot_a_id")
        validate_uuid(value=self.slot_b_id, field_name="slot_b_id")
        if self.slot_a_id == self.slot_b_id:
            raise ValueError("slot_a_id and slot_b_id must be distinct")
        if self.moved_from_a_user_id is None and self.moved_from_b_user_id is None:
            raise ValueError("At least one of moved_from_a_user_id or moved_from_b_user_id must be set")
        if self.moved_from_a_user_id is not None:
            validate_positive_snowflake(value=self.moved_from_a_user_id, field_name="moved_from_a_user_id")
        if self.moved_from_b_user_id is not None:
            validate_positive_snowflake(value=self.moved_from_b_user_id, field_name="moved_from_b_user_id")
        if (
            self.moved_from_a_user_id is not None
            and self.moved_from_b_user_id is not None
            and self.moved_from_a_user_id == self.moved_from_b_user_id
        ):
            raise ValueError("moved_from_a_user_id and moved_from_b_user_id must be distinct")
        validate_snowflake_tuple(value=self.displaced_user_ids, field_name="displaced_user_ids")


@dataclass(frozen=True, slots=True)
class CheckinPingedEvent:
    """Emitted when a T-15m check-in prompt is opened for a continuous shift."""

    rotation_id: UUID
    server_id: int
    checkin_id: UUID
    slot_id: UUID
    user_id: int
    shift_start_utc: datetime
    shift_end_utc: datetime
    deadline_at: datetime
    occurred_at: datetime

    def __post_init__(self) -> None:
        _validate_event_base(
            obj=self,
            rotation_id=self.rotation_id,
            server_id=self.server_id,
            occurred_at=self.occurred_at,
        )
        validate_uuid(value=self.checkin_id, field_name="checkin_id")
        validate_uuid(value=self.slot_id, field_name="slot_id")
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        shift_start = _normalize_grid_30m_field(obj=self, field_name="shift_start_utc", value=self.shift_start_utc)
        shift_end = _normalize_grid_30m_field(obj=self, field_name="shift_end_utc", value=self.shift_end_utc)
        validate_shift_window(start_utc=shift_start, end_utc=shift_end)
        _normalize_utc_field(obj=self, field_name="deadline_at", value=self.deadline_at)
        validate_checkin_deadline(
            pinged_at=self.occurred_at,
            deadline_at=self.deadline_at,
            shift_start_utc=shift_start,
            pinged_field="occurred_at",
        )


@dataclass(frozen=True, slots=True)
class CheckinConfirmedEvent:
    """Emitted when a player confirms an upcoming shift check-in."""

    rotation_id: UUID
    server_id: int
    checkin_id: UUID
    slot_id: UUID
    user_id: int
    shift_start_utc: datetime
    shift_end_utc: datetime
    occurred_at: datetime

    def __post_init__(self) -> None:
        _validate_event_base(
            obj=self,
            rotation_id=self.rotation_id,
            server_id=self.server_id,
            occurred_at=self.occurred_at,
        )
        validate_uuid(value=self.checkin_id, field_name="checkin_id")
        validate_uuid(value=self.slot_id, field_name="slot_id")
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        shift_start = _normalize_grid_30m_field(obj=self, field_name="shift_start_utc", value=self.shift_start_utc)
        shift_end = _normalize_grid_30m_field(obj=self, field_name="shift_end_utc", value=self.shift_end_utc)
        validate_shift_window(start_utc=shift_start, end_utc=shift_end)


@dataclass(frozen=True, slots=True)
class CheckinVacatedEvent:
    """Emitted when a check-in is declined, expires, or is cancelled and its shift is vacated."""

    rotation_id: UUID
    server_id: int
    checkin_id: UUID
    slot_id: UUID
    user_id: int
    status: RotationCheckinStatus
    vacated_block_starts_utc: tuple[datetime, ...]
    occurred_at: datetime

    def __post_init__(self) -> None:
        _validate_event_base(
            obj=self,
            rotation_id=self.rotation_id,
            server_id=self.server_id,
            occurred_at=self.occurred_at,
        )
        validate_uuid(value=self.checkin_id, field_name="checkin_id")
        validate_uuid(value=self.slot_id, field_name="slot_id")
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        if not isinstance(self.status, RotationCheckinStatus) or self.status not in (
            RotationCheckinStatus.DECLINED,
            RotationCheckinStatus.EXPIRED,
            RotationCheckinStatus.CANCELLED,
        ):
            raise ValueError("status must be 'declined', 'expired', or 'cancelled'")
        _normalize_grid_30m_tuple(
            obj=self,
            field_name="vacated_block_starts_utc",
            values=self.vacated_block_starts_utc,
        )


@dataclass(frozen=True, slots=True)
class FillRequestOpenedEvent:
    """Emitted when a Needs Cover or OPEN gap fill search begins."""

    rotation_id: UUID
    server_id: int
    fill_request_id: UUID
    slot_id: UUID
    holder_user_id: int | None
    reason: RotationFillReason
    gap_start_utc: datetime
    gap_end_utc: datetime
    occurred_at: datetime

    def __post_init__(self) -> None:
        _validate_event_base(
            obj=self,
            rotation_id=self.rotation_id,
            server_id=self.server_id,
            occurred_at=self.occurred_at,
        )
        validate_uuid(value=self.fill_request_id, field_name="fill_request_id")
        validate_uuid(value=self.slot_id, field_name="slot_id")
        if self.holder_user_id is not None:
            validate_positive_snowflake(value=self.holder_user_id, field_name="holder_user_id")
        validate_enum_member(value=self.reason, enum_cls=RotationFillReason, field_name="reason")
        validate_fill_holder_reason(holder_user_id=self.holder_user_id, reason=self.reason)
        gap_start = _normalize_grid_30m_field(obj=self, field_name="gap_start_utc", value=self.gap_start_utc)
        gap_end = _normalize_grid_30m_field(obj=self, field_name="gap_end_utc", value=self.gap_end_utc)
        if gap_end <= gap_start:
            raise ValueError("gap_end_utc must be after gap_start_utc")


@dataclass(frozen=True, slots=True)
class FillRequestPingBatchSentEvent:
    """Emitted after one batch of eligible candidates is pinged for a fill request."""

    rotation_id: UUID
    server_id: int
    fill_request_id: UUID
    slot_id: UUID
    pinged_user_ids: tuple[int, ...]
    next_ping_at: datetime | None
    occurred_at: datetime

    def __post_init__(self) -> None:
        _validate_event_base(
            obj=self,
            rotation_id=self.rotation_id,
            server_id=self.server_id,
            occurred_at=self.occurred_at,
        )
        validate_uuid(value=self.fill_request_id, field_name="fill_request_id")
        validate_uuid(value=self.slot_id, field_name="slot_id")
        validate_snowflake_tuple(value=self.pinged_user_ids, field_name="pinged_user_ids", non_empty=True)
        _normalize_optional_utc_field(obj=self, field_name="next_ping_at", value=self.next_ping_at)


@dataclass(frozen=True, slots=True)
class FillRequestRolledOverEvent:
    """Emitted when an unclaimed Needs Cover search advances to the next 30-minute block."""

    rotation_id: UUID
    server_id: int
    fill_request_id: UUID
    slot_id: UUID
    previous_target_block_utc: datetime
    new_target_block_utc: datetime
    occurred_at: datetime

    def __post_init__(self) -> None:
        _validate_event_base(
            obj=self,
            rotation_id=self.rotation_id,
            server_id=self.server_id,
            occurred_at=self.occurred_at,
        )
        validate_uuid(value=self.fill_request_id, field_name="fill_request_id")
        validate_uuid(value=self.slot_id, field_name="slot_id")
        prev_target = _normalize_grid_30m_field(
            obj=self,
            field_name="previous_target_block_utc",
            value=self.previous_target_block_utc,
        )
        new_target = _normalize_grid_30m_field(
            obj=self,
            field_name="new_target_block_utc",
            value=self.new_target_block_utc,
        )
        if new_target <= prev_target:
            raise ValueError("new_target_block_utc must be after previous_target_block_utc")


@dataclass(frozen=True, slots=True)
class FillRequestClosedEvent:
    """Emitted when an active fill request is filled, expired, or cancelled."""

    rotation_id: UUID
    server_id: int
    fill_request_id: UUID
    slot_id: UUID
    status: RotationFillStatus
    claimed_by_user_id: int | None
    prompt_message_id: int | None
    occurred_at: datetime

    def __post_init__(self) -> None:
        _validate_event_base(
            obj=self,
            rotation_id=self.rotation_id,
            server_id=self.server_id,
            occurred_at=self.occurred_at,
        )
        validate_uuid(value=self.fill_request_id, field_name="fill_request_id")
        validate_uuid(value=self.slot_id, field_name="slot_id")
        if not isinstance(self.status, RotationFillStatus) or self.status is RotationFillStatus.ACTIVE:
            raise ValueError("status must be a terminal RotationFillStatus value")
        if self.claimed_by_user_id is not None:
            validate_positive_snowflake(value=self.claimed_by_user_id, field_name="claimed_by_user_id")
            # One-way check: status=FILLED with claimed_by_user_id=None is intentionally allowed
            # (for example, when filled by the auto-scheduler or a leader override).
            if self.status is not RotationFillStatus.FILLED:
                raise ValueError("claimed_by_user_id can only be set when status is 'filled'")
        if self.prompt_message_id is not None:
            validate_positive_snowflake(value=self.prompt_message_id, field_name="prompt_message_id")


@dataclass(frozen=True, slots=True)
class PlaytimeSessionStartedEvent:
    """Emitted when second-accurate playtime tracking begins for a player on a slot."""

    rotation_id: UUID
    server_id: int
    session_id: UUID
    slot_id: UUID
    user_id: int
    started_at: datetime
    occurred_at: datetime

    def __post_init__(self) -> None:
        _validate_event_base(
            obj=self,
            rotation_id=self.rotation_id,
            server_id=self.server_id,
            occurred_at=self.occurred_at,
        )
        validate_uuid(value=self.session_id, field_name="session_id")
        validate_uuid(value=self.slot_id, field_name="slot_id")
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        _normalize_utc_field(obj=self, field_name="started_at", value=self.started_at)


@dataclass(frozen=True, slots=True)
class PlaytimeSessionEndedEvent:
    """Emitted when an active playtime session closes and adds seconds to permanent totals."""

    rotation_id: UUID
    server_id: int
    session_id: UUID
    slot_id: UUID | None
    user_id: int
    elapsed_seconds: int
    end_reason: RotationPlaytimeEndReason
    ended_at: datetime
    occurred_at: datetime

    def __post_init__(self) -> None:
        _validate_event_base(
            obj=self,
            rotation_id=self.rotation_id,
            server_id=self.server_id,
            occurred_at=self.occurred_at,
        )
        validate_uuid(value=self.session_id, field_name="session_id")
        if self.slot_id is not None:
            validate_uuid(value=self.slot_id, field_name="slot_id")
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        validate_non_negative_int(value=self.elapsed_seconds, field_name="elapsed_seconds")
        validate_enum_member(value=self.end_reason, enum_cls=RotationPlaytimeEndReason, field_name="end_reason")
        _normalize_utc_field(obj=self, field_name="ended_at", value=self.ended_at)


@dataclass(frozen=True, slots=True)
class StickyBoardInvalidatedEvent:
    """Emitted when a rotation channel's sticky claim board should be refreshed or removed."""

    rotation_id: UUID
    server_id: int
    channel_id: int
    remove: bool
    occurred_at: datetime

    def __post_init__(self) -> None:
        _validate_event_base(
            obj=self,
            rotation_id=self.rotation_id,
            server_id=self.server_id,
            occurred_at=self.occurred_at,
        )
        validate_positive_snowflake(value=self.channel_id, field_name="channel_id")
        validate_bool(value=self.remove, field_name="remove")


@dataclass(frozen=True, slots=True)
class SchedulerWakeRequestedEvent:
    """Emitted to nudge the background scheduler toward an earlier wake timestamp."""

    rotation_id: UUID
    server_id: int
    wake_kind: RotationWakeKind
    wake_at_utc: datetime
    occurred_at: datetime

    def __post_init__(self) -> None:
        _validate_event_base(
            obj=self,
            rotation_id=self.rotation_id,
            server_id=self.server_id,
            occurred_at=self.occurred_at,
        )
        validate_enum_member(value=self.wake_kind, enum_cls=RotationWakeKind, field_name="wake_kind")
        _normalize_utc_field(obj=self, field_name="wake_at_utc", value=self.wake_at_utc)


type RotationDomainEvent = (
    RotationCreatedEvent
    | RotationUpdatedEvent
    | RotationDeletedEvent
    | RotationStartedEvent
    | RotationStoppedEvent
    | RotationMemberRemovedEvent
    | BlocksAssignedEvent
    | BlocksVacatedEvent
    | SlotsSwappedEvent
    | CheckinPingedEvent
    | CheckinConfirmedEvent
    | CheckinVacatedEvent
    | FillRequestOpenedEvent
    | FillRequestPingBatchSentEvent
    | FillRequestRolledOverEvent
    | FillRequestClosedEvent
    | PlaytimeSessionStartedEvent
    | PlaytimeSessionEndedEvent
    | StickyBoardInvalidatedEvent
    | SchedulerWakeRequestedEvent
)
