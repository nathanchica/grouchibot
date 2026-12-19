"""Strict Pydantic input validation models for the rotation v2 data layer."""

import re
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Final, Literal, LiteralString, Self, cast
from uuid import UUID

from pydantic import AfterValidator, BeforeValidator, Field, model_validator
from pydantic_core import PydanticCustomError

from data.common.validators import (
    DataInputModel,
    NonNegativeBigInt,
    NormalizedUUID,
    PositiveBigInt,
    SnowflakeId,
    UniqueSnowflakeTuple,
    UnsetOrNullableSnowflakeId,
    UnsetOrSnowflakeId,
    UnsetOrUniqueSnowflakeTuple,
    UtcDatetime,
    coerce_non_string_iterable,
    ensure_utc_datetime,
    normalize_single_line,
    str_enum_validator,
    unset_aware_before_validator,
)
from data.rotation_v2.constants import (
    DEFAULT_ROTATION_MEMBERS_PAGE_SIZE,
    DEFAULT_ROTATION_PAGE_SIZE,
    MAX_AUTOCOMPLETE_LIMIT,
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
from data.rotation_v2.grid import is_on_30m_grid
from utils.constants import MAX_SMALLINT
from utils.types import UNSET, UnsetType

_ROTATION_ALIAS_RE = re.compile(ROTATION_ALIAS_PATTERN)


class RotationFieldErrorType(StrEnum):
    """Structured `PydanticCustomError` codes for rotation v2 structural input fields."""

    NAME_MISSING = "rotation_name_missing"
    NAME_TOO_LONG = "rotation_name_too_long"
    ALIAS_MISSING = "rotation_alias_missing"
    ALIAS_INVALID_FORMAT = "rotation_alias_invalid_format"
    DESCRIPTION_TOO_LONG = "rotation_description_too_long"
    TEAM_NAME_MISSING = "rotation_team_name_missing"
    TEAM_NAME_TOO_LONG = "rotation_team_name_too_long"
    SLOT_NAME_MISSING = "rotation_slot_name_missing"
    SLOT_NAME_TOO_LONG = "rotation_slot_name_too_long"
    BLOCK_NOT_ALIGNED = "rotation_block_not_aligned"
    SEED_BLOCK_COUNT_INVALID = "rotation_seed_block_count_invalid"


def _field_error(
    *,
    error_type: RotationFieldErrorType,
    message_template: LiteralString,
    context: dict[str, object] | None = None,
) -> PydanticCustomError:
    """Builds a `PydanticCustomError` from a structured error enum and literal message template."""
    # Pyright expects LiteralString for PydanticCustomError's error_type, while StrEnum.value is typed as str.
    return PydanticCustomError(cast(LiteralString, error_type.value), message_template, context)


def _coerce_single_line_name(
    value: object,
    *,
    field_name: str,
    max_length: int,
    missing_error_type: RotationFieldErrorType,
    too_long_error_type: RotationFieldErrorType,
) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    normalized = normalize_single_line(text=value)
    if normalized is None:
        raise _field_error(
            error_type=missing_error_type,
            message_template="{field_name} must be between 1 and {max_length} characters",
            context={"field_name": field_name, "max_length": max_length},
        )
    if len(normalized) > max_length:
        raise _field_error(
            error_type=too_long_error_type,
            message_template="{field_name} must be at most {max_length} characters",
            context={"field_name": field_name, "max_length": max_length},
        )
    return normalized


def _coerce_rotation_name(value: object) -> str:
    return _coerce_single_line_name(
        value,
        field_name="name",
        max_length=ROTATION_NAME_MAX_LENGTH,
        missing_error_type=RotationFieldErrorType.NAME_MISSING,
        too_long_error_type=RotationFieldErrorType.NAME_TOO_LONG,
    )


def _coerce_rotation_alias(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("alias must be a string")
    normalized = value.strip().lower()
    if not normalized:
        raise _field_error(
            error_type=RotationFieldErrorType.ALIAS_MISSING,
            message_template=(
                "alias must be 1 to {max_length} characters using only letters, numbers, hyphens, and underscores"
            ),
            context={"max_length": ROTATION_ALIAS_MAX_LENGTH},
        )
    if not _ROTATION_ALIAS_RE.fullmatch(normalized):
        raise _field_error(
            error_type=RotationFieldErrorType.ALIAS_INVALID_FORMAT,
            message_template=(
                "alias must be 1 to {max_length} characters using only letters, numbers, hyphens, and underscores"
            ),
            context={"alias": normalized, "max_length": ROTATION_ALIAS_MAX_LENGTH},
        )
    return normalized


def _coerce_rotation_alias_prefix(value: object) -> str | None:
    if not isinstance(value, str):
        raise ValueError("alias_prefix must be a string")
    normalized = value.strip().lower()
    if not normalized:
        return ""
    if not _ROTATION_ALIAS_RE.fullmatch(normalized):
        return None
    return normalized


def _coerce_optional_description(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("description must be a string or None")
    normalized = normalize_single_line(text=value)
    if normalized is None:
        return None
    if len(normalized) > ROTATION_DESCRIPTION_MAX_LENGTH:
        raise _field_error(
            error_type=RotationFieldErrorType.DESCRIPTION_TOO_LONG,
            message_template="description must be at most {max_length} characters",
            context={"max_length": ROTATION_DESCRIPTION_MAX_LENGTH},
        )
    return normalized


def _coerce_rotation_team_name(value: object) -> str:
    return _coerce_single_line_name(
        value,
        field_name="team name",
        max_length=ROTATION_TEAM_NAME_MAX_LENGTH,
        missing_error_type=RotationFieldErrorType.TEAM_NAME_MISSING,
        too_long_error_type=RotationFieldErrorType.TEAM_NAME_TOO_LONG,
    )


def _coerce_rotation_slot_name(value: object) -> str:
    return _coerce_single_line_name(
        value,
        field_name="slot name",
        max_length=ROTATION_SLOT_NAME_MAX_LENGTH,
        missing_error_type=RotationFieldErrorType.SLOT_NAME_MISSING,
        too_long_error_type=RotationFieldErrorType.SLOT_NAME_TOO_LONG,
    )


def _coerce_grid_30m_utc(value: object) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError("must be a datetime")
    utc = ensure_utc_datetime(value)
    if not is_on_30m_grid(ts=utc):
        raise _field_error(
            error_type=RotationFieldErrorType.BLOCK_NOT_ALIGNED,
            message_template="timestamp must align to a UTC :00 or :30 boundary",
            context={"value": utc.isoformat()},
        )
    return utc


def _coerce_optional_utc_datetime(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, datetime):
        raise ValueError("must be a datetime or None")
    return ensure_utc_datetime(value)


def _coerce_seed_block_count(value: object) -> int:
    # Enforce PostgreSQL SMALLINT bounds here; the 36-block shift policy cap lives in services.
    if isinstance(value, bool) or not isinstance(value, int) or not (1 <= value <= MAX_SMALLINT):
        raise _field_error(
            error_type=RotationFieldErrorType.SEED_BLOCK_COUNT_INVALID,
            message_template="block_count must be an integer between 1 and {max_value}",
            context={"max_value": MAX_SMALLINT},
        )
    return value


def _coerce_iterable_to_tuple(value: object) -> tuple[object, ...]:
    return coerce_non_string_iterable(
        value,
        error_message="must be an iterable, not a single string, bytes, mapping, or non-iterable",
    )


def _dedupe_preserve_order[T](items: tuple[T, ...]) -> tuple[T, ...]:
    return tuple(dict.fromkeys(items))


RotationAccessField = Annotated[RotationAccess, str_enum_validator(RotationAccess)]
RotationStatusField = Annotated[RotationStatus, str_enum_validator(RotationStatus)]
RotationBlockSourceField = Annotated[RotationBlockSource, str_enum_validator(RotationBlockSource)]
RotationBlockStateField = Annotated[RotationBlockState, str_enum_validator(RotationBlockState)]
TerminalRotationCheckinStatus = Literal[
    RotationCheckinStatus.CONFIRMED,
    RotationCheckinStatus.DECLINED,
    RotationCheckinStatus.EXPIRED,
    RotationCheckinStatus.CANCELLED,
]
_TERMINAL_CHECKIN_STATUSES: Final[tuple[TerminalRotationCheckinStatus, ...]] = (
    RotationCheckinStatus.CONFIRMED,
    RotationCheckinStatus.DECLINED,
    RotationCheckinStatus.EXPIRED,
    RotationCheckinStatus.CANCELLED,
)
TerminalRotationCheckinStatusField = Annotated[
    TerminalRotationCheckinStatus,
    str_enum_validator(RotationCheckinStatus, allowed=_TERMINAL_CHECKIN_STATUSES),
]
RotationFillReasonField = Annotated[RotationFillReason, str_enum_validator(RotationFillReason)]
TerminalRotationFillStatus = Literal[
    RotationFillStatus.FILLED,
    RotationFillStatus.EXPIRED,
    RotationFillStatus.CANCELLED,
]
_TERMINAL_FILL_STATUSES: Final[tuple[TerminalRotationFillStatus, ...]] = (
    RotationFillStatus.FILLED,
    RotationFillStatus.EXPIRED,
    RotationFillStatus.CANCELLED,
)
TerminalRotationFillStatusField = Annotated[
    TerminalRotationFillStatus,
    str_enum_validator(RotationFillStatus, allowed=_TERMINAL_FILL_STATUSES),
]
RotationOptOutReasonField = Annotated[RotationOptOutReason, str_enum_validator(RotationOptOutReason)]
RotationPlaytimeEndReasonField = Annotated[RotationPlaytimeEndReason, str_enum_validator(RotationPlaytimeEndReason)]

RotationName = Annotated[str, BeforeValidator(_coerce_rotation_name)]
RotationAlias = Annotated[str, BeforeValidator(_coerce_rotation_alias)]
RotationAliasPrefix = Annotated[str | None, BeforeValidator(_coerce_rotation_alias_prefix)]
RotationDescription = Annotated[str | None, BeforeValidator(_coerce_optional_description)]
RotationTeamName = Annotated[str, BeforeValidator(_coerce_rotation_team_name)]
RotationSlotName = Annotated[str, BeforeValidator(_coerce_rotation_slot_name)]
Grid30mUtcDatetime = Annotated[datetime, BeforeValidator(_coerce_grid_30m_utc)]
SeedBlockCount = Annotated[int, BeforeValidator(_coerce_seed_block_count)]

UnsetOrRotationName = Annotated[str | UnsetType, unset_aware_before_validator(_coerce_rotation_name)]
UnsetOrRotationAlias = Annotated[str | UnsetType, unset_aware_before_validator(_coerce_rotation_alias)]
UnsetOrRotationAccess = Annotated[RotationAccess | UnsetType, str_enum_validator(RotationAccess, allow_unset=True)]
UnsetOrRotationDescription = Annotated[
    str | UnsetType | None,
    unset_aware_before_validator(_coerce_optional_description),
]
UnsetOrGrid30mUtcDatetime = Annotated[datetime | UnsetType, unset_aware_before_validator(_coerce_grid_30m_utc)]
UnsetOrNullableUtcDatetime = Annotated[
    datetime | UnsetType | None,
    unset_aware_before_validator(_coerce_optional_utc_datetime),
]


class RotationBlockWrite(DataInputModel):
    """Validated write payload for inserting or replacing one 30-minute block."""

    slot_id: NormalizedUUID
    block_start_utc: Grid30mUtcDatetime
    user_id: SnowflakeId
    source: RotationBlockSourceField
    state: RotationBlockStateField
    starts_new_stint: bool = False

    @model_validator(mode="after")
    def _validate_source_state(self) -> Self:
        # Claimed and pre-seeded blocks are locked immediately and never start unconfirmed.
        if (
            self.source in (RotationBlockSource.CLAIM, RotationBlockSource.SEED)
            and self.state is RotationBlockState.UNCONFIRMED
        ):
            raise ValueError(f"Block with source '{self.source.value}' cannot have state 'unconfirmed'")
        return self


class RotationOptOutWrite(DataInputModel):
    """Validated write payload for recording a single-block opt-out."""

    rotation_id: NormalizedUUID
    user_id: SnowflakeId
    block_start_utc: Grid30mUtcDatetime
    reason: RotationOptOutReasonField


def _validate_unique_block_writes(blocks: tuple[RotationBlockWrite, ...]) -> tuple[RotationBlockWrite, ...]:
    # Reject duplicate slot keys (which fail PostgreSQL ON CONFLICT DO UPDATE) and intra-batch double-booking.
    seen_slot_blocks: set[tuple[UUID, datetime]] = set()
    seen_user_blocks: set[tuple[int, datetime]] = set()
    for block in blocks:
        slot_key = (block.slot_id, block.block_start_utc)
        if slot_key in seen_slot_blocks:
            raise ValueError(f"Duplicate block write for slot '{block.slot_id}' at {block.block_start_utc.isoformat()}")
        user_key = (block.user_id, block.block_start_utc)
        if user_key in seen_user_blocks:
            raise ValueError(f"Duplicate block write for user '{block.user_id}' at {block.block_start_utc.isoformat()}")
        seen_slot_blocks.add(slot_key)
        seen_user_blocks.add(user_key)
    return blocks


def _validate_unique_opt_out_writes(opt_outs: tuple[RotationOptOutWrite, ...]) -> tuple[RotationOptOutWrite, ...]:
    seen_keys: set[tuple[UUID, int, datetime]] = set()
    for opt_out in opt_outs:
        key = (opt_out.rotation_id, opt_out.user_id, opt_out.block_start_utc)
        if key in seen_keys:
            raise ValueError(
                f"Duplicate opt-out write for user '{opt_out.user_id}' at {opt_out.block_start_utc.isoformat()}"
            )
        seen_keys.add(key)
    return opt_outs


Grid30mUtcTuple = Annotated[
    tuple[Grid30mUtcDatetime, ...],
    BeforeValidator(_coerce_iterable_to_tuple),
    AfterValidator(_dedupe_preserve_order),
]
BlockWriteTuple = Annotated[
    tuple[RotationBlockWrite, ...],
    BeforeValidator(_coerce_iterable_to_tuple),
    AfterValidator(_validate_unique_block_writes),
]
OptOutWriteTuple = Annotated[
    tuple[RotationOptOutWrite, ...],
    BeforeValidator(_coerce_iterable_to_tuple),
    AfterValidator(_validate_unique_opt_out_writes),
]
OptOutReasonTuple = Annotated[
    tuple[RotationOptOutReasonField, ...],
    BeforeValidator(_coerce_iterable_to_tuple),
    AfterValidator(_dedupe_preserve_order),
]


class GetRotationInput(DataInputModel):
    """Validated input for fetching one rotation record."""

    server_id: SnowflakeId | None = None
    rotation_id: NormalizedUUID | None = None
    alias: RotationAlias | None = None
    channel_id: SnowflakeId | None = None

    @model_validator(mode="after")
    def _validate_selector(self) -> Self:
        provided = sum(value is not None for value in (self.rotation_id, self.alias, self.channel_id))
        if provided == 0:
            raise ValueError("One of rotation_id, alias, or channel_id must be provided")
        if provided > 1:
            raise ValueError("Provide only one of rotation_id, alias, or channel_id")
        if (self.alias is not None or self.channel_id is not None) and self.server_id is None:
            raise ValueError("server_id is required when looking up a rotation by alias or channel_id")
        return self


class ListRotationsInput(DataInputModel):
    """Validated input for paginated server rotation listings."""

    server_id: SnowflakeId
    page: NonNegativeBigInt = 0
    page_size: PositiveBigInt = DEFAULT_ROTATION_PAGE_SIZE
    alias_prefix: RotationAliasPrefix = ""
    status: RotationStatusField | None = None


class CreateRotationInput(DataInputModel):
    """Validated input for inserting a standalone rotation record."""

    server_id: SnowflakeId
    channel_id: SnowflakeId
    name: RotationName
    alias: RotationAlias
    created_by: SnowflakeId
    curr_time: UtcDatetime
    access: RotationAccessField = RotationAccess.PUBLIC
    description: RotationDescription = None
    role_id: SnowflakeId | None = None


class UpdateRotationInput(DataInputModel):
    """Validated input for partially updating rotation settings or channel binding."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    curr_time: UtcDatetime
    name: UnsetOrRotationName = UNSET
    alias: UnsetOrRotationAlias = UNSET
    access: UnsetOrRotationAccess = UNSET
    description: UnsetOrRotationDescription = UNSET
    role_id: UnsetOrNullableSnowflakeId = UNSET
    channel_id: UnsetOrSnowflakeId = UNSET

    @property
    def has_changes(self) -> bool:
        """Returns True when at least one updatable field was explicitly provided."""
        return any(
            not isinstance(val, UnsetType)
            for val in (self.name, self.alias, self.access, self.description, self.role_id, self.channel_id)
        )


class SetRotationStatusInput(DataInputModel):
    """Validated input for persisting rotation status alongside its horizon and start timestamp."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    status: RotationStatusField
    curr_time: UtcDatetime
    horizon_end_utc: Grid30mUtcDatetime | None = None
    started_at: UtcDatetime | None = None

    @model_validator(mode="after")
    def _validate_status_columns(self) -> Self:
        if self.status is RotationStatus.STOPPED and self.horizon_end_utc is not None:
            raise ValueError("horizon_end_utc must be None when status is stopped")
        if self.status is RotationStatus.RUNNING:
            if self.horizon_end_utc is None:
                raise ValueError("horizon_end_utc is required when status is running")
            if self.started_at is None:
                raise ValueError("started_at is required when status is running")
        if self.horizon_end_utc is not None and self.started_at is not None and self.horizon_end_utc <= self.started_at:
            raise ValueError("horizon_end_utc must be after started_at")
        return self


class SetRotationHorizonInput(DataInputModel):
    """Validated input for advancing a running rotation's populated block horizon."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    horizon_end_utc: Grid30mUtcDatetime
    curr_time: UtcDatetime

    @model_validator(mode="after")
    def _validate_horizon(self) -> Self:
        if self.horizon_end_utc <= self.curr_time:
            raise ValueError("horizon_end_utc must be after curr_time")
        return self


class ListRotationMembersInput(DataInputModel):
    """Validated input for listing paginated rotation roster members."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    page: NonNegativeBigInt = 0
    page_size: PositiveBigInt = DEFAULT_ROTATION_MEMBERS_PAGE_SIZE
    leaders_first: bool = True


class RosterUsersInput(DataInputModel):
    """Validated input for adding/removing leaders or adding roster members."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    user_ids: Annotated[UniqueSnowflakeTuple, Field(min_length=1)]
    curr_time: UtcDatetime


class CreateTeamInput(DataInputModel):
    """Validated input for creating a team inside a rotation."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    name: RotationTeamName
    curr_time: UtcDatetime


class RenameTeamInput(DataInputModel):
    """Validated input for renaming an existing rotation team."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    team_id: NormalizedUUID
    name: RotationTeamName
    curr_time: UtcDatetime


class CreateSlotInput(DataInputModel):
    """Validated input for adding a slot to a rotation team."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    team_id: NormalizedUUID
    name: RotationSlotName
    curr_time: UtcDatetime


class RenameSlotInput(DataInputModel):
    """Validated input for renaming an existing rotation slot."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    slot_id: NormalizedUUID
    name: RotationSlotName
    curr_time: UtcDatetime


class SetSlotPrioritiesInput(DataInputModel):
    """Validated input for replacing a slot's priority roster members."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    slot_id: NormalizedUUID
    user_ids: UniqueSnowflakeTuple
    curr_time: UtcDatetime


class SetSlotSeedInput(DataInputModel):
    """Validated input for saving a pre-start seed on a stopped rotation slot."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    slot_id: NormalizedUUID
    user_id: SnowflakeId
    block_count: SeedBlockCount
    curr_time: UtcDatetime


class SearchTeamsInput(DataInputModel):
    """Validated input for channel-scoped team autocomplete queries."""

    server_id: SnowflakeId
    channel_id: SnowflakeId
    query: str = ""
    limit: Annotated[int, Field(ge=1, le=MAX_AUTOCOMPLETE_LIMIT)] = MAX_AUTOCOMPLETE_LIMIT


class SearchSlotsInput(DataInputModel):
    """Validated input for channel-scoped slot autocomplete queries."""

    server_id: SnowflakeId
    channel_id: SnowflakeId
    query: str = ""
    team_id: NormalizedUUID | None = None
    limit: Annotated[int, Field(ge=1, le=MAX_AUTOCOMPLETE_LIMIT)] = MAX_AUTOCOMPLETE_LIMIT


class GetSchedulingSnapshotInput(DataInputModel):
    """Validated input for loading an auto-scheduler snapshot and rolling 7-day playtime."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    window_start_utc: Grid30mUtcDatetime
    window_end_utc: Grid30mUtcDatetime
    history_start_utc: UtcDatetime
    as_of_utc: UtcDatetime

    @model_validator(mode="after")
    def _validate_windows(self) -> Self:
        if self.window_end_utc <= self.window_start_utc:
            raise ValueError("window_end_utc must be after window_start_utc")
        if self.as_of_utc < self.history_start_utc:
            raise ValueError("as_of_utc cannot be earlier than history_start_utc")
        if self.history_start_utc > self.window_start_utc:
            raise ValueError("history_start_utc must be on or before window_start_utc")
        return self


class GetBlocksInput(DataInputModel):
    """Validated input for loading discrete 30-minute blocks in `[start_utc, end_utc)`."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    start_utc: Grid30mUtcDatetime
    end_utc: Grid30mUtcDatetime
    slot_id: NormalizedUUID | None = None
    user_id: SnowflakeId | None = None

    @model_validator(mode="after")
    def _validate_range(self) -> Self:
        if self.end_utc <= self.start_utc:
            raise ValueError("end_utc must be after start_utc")
        return self


class UpsertBlocksInput(DataInputModel):
    """Validated input for atomically writing a non-empty batch of 30-minute blocks."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    blocks: Annotated[BlockWriteTuple, Field(min_length=1)]
    curr_time: UtcDatetime


class DeleteBlocksInput(DataInputModel):
    """Validated input for deleting discrete 30-minute blocks from a slot."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    slot_id: NormalizedUUID
    block_starts_utc: Annotated[Grid30mUtcTuple, Field(min_length=1)]


class DeleteBlocksFromInput(DataInputModel):
    """Validated input for bulk deleting active and upcoming blocks starting at `from_utc`."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    from_utc: Grid30mUtcDatetime


class DeleteUserBlocksFromInput(DataInputModel):
    """Validated input for deleting one player's blocks starting at `from_utc`."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    user_id: SnowflakeId
    from_utc: Grid30mUtcDatetime


class UpdateBlocksStateInput(DataInputModel):
    """Validated input for transitioning the state of specific slot blocks."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    slot_id: NormalizedUUID
    block_starts_utc: Annotated[Grid30mUtcTuple, Field(min_length=1)]
    new_state: RotationBlockStateField
    curr_time: UtcDatetime


class RecordOptOutsInput(DataInputModel):
    """Validated input for inserting single-block opt-outs (idempotent per key)."""

    opt_outs: Annotated[OptOutWriteTuple, Field(min_length=1)]
    curr_time: UtcDatetime


class CreateCheckinInput(DataInputModel):
    """Validated input for opening a 2-stage shift check-in."""

    rotation_id: NormalizedUUID
    slot_id: NormalizedUUID
    user_id: SnowflakeId
    shift_start_utc: Grid30mUtcDatetime
    shift_end_utc: Grid30mUtcDatetime
    pinged_at: UtcDatetime
    deadline_at: UtcDatetime
    message_id: SnowflakeId | None = None

    @model_validator(mode="after")
    def _validate_checkin(self) -> Self:
        if self.shift_end_utc <= self.shift_start_utc:
            raise ValueError("shift_end_utc must be after shift_start_utc")
        if self.deadline_at < self.pinged_at:
            raise ValueError("deadline_at cannot be earlier than pinged_at")
        if self.deadline_at > self.shift_start_utc:
            raise ValueError("deadline_at cannot be after shift_start_utc")
        return self


class ResolveCheckinInput(DataInputModel):
    """Validated input for transitioning a pinged check-in to a terminal status."""

    checkin_id: NormalizedUUID
    status: TerminalRotationCheckinStatusField
    resolved_at: UtcDatetime


class CreateFillRequestInput(DataInputModel):
    """Validated input for opening an active cover or OPEN gap fill request."""

    rotation_id: NormalizedUUID
    slot_id: NormalizedUUID
    reason: RotationFillReasonField
    gap_start_utc: Grid30mUtcDatetime
    gap_end_utc: Grid30mUtcDatetime
    current_target_block_utc: Grid30mUtcDatetime
    curr_time: UtcDatetime
    holder_user_id: SnowflakeId | None = None
    requested_by_user_id: SnowflakeId | None = None
    next_ping_at: UtcDatetime | None = None
    prompt_message_id: SnowflakeId | None = None

    @model_validator(mode="after")
    def _validate_gap(self) -> Self:
        # One-way check: active cover sets holder_user_id (Needs Cover), while pre-start
        # imminent cover intentionally leaves it None to open an OPEN gap directly.
        if self.holder_user_id is not None and self.reason is not RotationFillReason.COVER_REQUESTED:
            raise ValueError("holder_user_id can only be set when reason is 'cover_requested'")
        if self.gap_end_utc <= self.gap_start_utc:
            raise ValueError("gap_end_utc must be after gap_start_utc")
        if not (self.gap_start_utc <= self.current_target_block_utc < self.gap_end_utc):
            raise ValueError("current_target_block_utc must fall within [gap_start_utc, gap_end_utc)")
        return self


class UpdateFillRequestProgressInput(DataInputModel):
    """Validated input for recording a fill ping batch, rollover block, or prompt message ID.

    All optional fields use `UNSET` to mean "leave unchanged". When `pinged_user_ids` is provided,
    it replaces the stored list (pass `()` to reset on rollover).
    """

    fill_request_id: NormalizedUUID
    curr_time: UtcDatetime
    pinged_user_ids: UnsetOrUniqueSnowflakeTuple = UNSET
    current_target_block_utc: UnsetOrGrid30mUtcDatetime = UNSET
    next_ping_at: UnsetOrNullableUtcDatetime = UNSET
    prompt_message_id: UnsetOrNullableSnowflakeId = UNSET

    @property
    def has_changes(self) -> bool:
        """Returns True when at least one progress field was explicitly provided."""
        return any(
            not isinstance(val, UnsetType)
            for val in (
                self.pinged_user_ids,
                self.current_target_block_utc,
                self.next_ping_at,
                self.prompt_message_id,
            )
        )


class CloseFillRequestInput(DataInputModel):
    """Validated input for closing an active fill request."""

    fill_request_id: NormalizedUUID
    status: TerminalRotationFillStatusField
    curr_time: UtcDatetime


class StartPlaytimeSessionInput(DataInputModel):
    """Validated input for opening a second-accurate playtime session."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    slot_id: NormalizedUUID
    user_id: SnowflakeId
    started_at: UtcDatetime


class ClosePlaytimeSessionInput(DataInputModel):
    """Validated input for closing an active playtime session and incrementing permanent totals."""

    session_id: NormalizedUUID
    ended_at: UtcDatetime
    end_reason: RotationPlaytimeEndReasonField


class GetRollingPlaytimeInput(DataInputModel):
    """Validated input for summing tracked playtime seconds over a rolling window."""

    rotation_id: NormalizedUUID
    window_start_utc: UtcDatetime
    as_of_utc: UtcDatetime
    user_ids: UniqueSnowflakeTuple | None = None

    @model_validator(mode="after")
    def _validate_window(self) -> Self:
        if self.as_of_utc < self.window_start_utc:
            raise ValueError("as_of_utc cannot be earlier than window_start_utc")
        return self


class PruneHistoryInput(DataInputModel):
    """Validated input for pruning expired historical rotation v2 rows."""

    curr_time: UtcDatetime
    blocks_before_utc: Grid30mUtcDatetime
    checkins_before_utc: UtcDatetime
    fills_before_utc: UtcDatetime
    opt_outs_before_utc: Grid30mUtcDatetime
    playtime_sessions_before_utc: UtcDatetime

    @model_validator(mode="after")
    def _validate_cutoffs(self) -> Self:
        cutoffs = (
            ("blocks_before_utc", self.blocks_before_utc),
            ("checkins_before_utc", self.checkins_before_utc),
            ("fills_before_utc", self.fills_before_utc),
            ("opt_outs_before_utc", self.opt_outs_before_utc),
            ("playtime_sessions_before_utc", self.playtime_sessions_before_utc),
        )
        for field_name, cutoff in cutoffs:
            if cutoff > self.curr_time:
                raise ValueError(f"{field_name} cannot be later than curr_time")
        return self


class DeleteOptOutsInput(DataInputModel):
    """Validated input for clearing a user's opt-outs matching optional reasons."""

    rotation_id: NormalizedUUID
    user_id: SnowflakeId
    block_starts_utc: Annotated[Grid30mUtcTuple, Field(min_length=1)]
    reasons: Annotated[OptOutReasonTuple, Field(min_length=1)] | None = None
