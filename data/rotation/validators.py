from datetime import timedelta
from enum import StrEnum
from typing import Annotated
from uuid import UUID

from pydantic import AfterValidator, BeforeValidator, Field, model_validator
from pydantic_core import PydanticCustomError

from data.common.validators import (
    BigInt,
    DataInputModel,
    NormalizedUUID,
    PositiveBigInt,
    SnowflakeId,
    UniqueSnowflakes,
    UtcDatetime,
    coerce_non_string_iterable,
    normalize_single_line,
    str_enum_validator,
)
from data.party.constants import PartyAccess
from data.party.validators import (
    PartyAccessField,
    PartyAlias,
    PartyAliasPrefix,
    PartyDescription,
    PartyLookupAlias,
    PartyName,
    UnsetOrPartyAccess,
    UnsetOrPartyAlias,
    UnsetOrPartyDescription,
    UnsetOrPartyName,
)
from data.rotation.constants import (
    DEFAULT_ROTATION_MEMBERS_PAGE_SIZE,
    DEFAULT_ROTATION_PAGE_SIZE,
    MAX_ROTATION_TEAMS,
    MAX_SHIFT_DURATION_HOURS,
    MAX_SHIFT_DURATION_SECONDS,
    MAX_TEAM_SLOTS,
    ROTATION_SLOT_NAME_MAX_LENGTH,
    ROTATION_TEAM_NAME_MAX_LENGTH,
    SHIFT_STEP_SECONDS,
    RotationFillReason,
    RotationOptOutReason,
    RotationStatus,
)
from data.rotation.types import RotationShiftEndUpdate, RotationShiftWrite
from utils.types import UNSET, UnsetType

RotationStatusField = Annotated[RotationStatus, str_enum_validator(RotationStatus)]
RotationFillReasonField = Annotated[RotationFillReason, str_enum_validator(RotationFillReason)]
RotationOptOutReasonField = Annotated[RotationOptOutReason, str_enum_validator(RotationOptOutReason)]


class RotationFieldErrorType(StrEnum):
    """Structured `PydanticCustomError` error types for rotation team and slot fields."""

    TEAM_NAME_MISSING = "rotation_team_name_missing"
    TEAM_NAME_TOO_LONG = "rotation_team_name_too_long"
    SLOT_NAME_MISSING = "rotation_slot_name_missing"
    SLOT_NAME_TOO_LONG = "rotation_slot_name_too_long"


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
        raise PydanticCustomError(
            missing_error_type,
            "{field_name} must be between 1 and {max_length} characters",
            {"field_name": field_name, "max_length": max_length},
        )
    if len(normalized) > max_length:
        raise PydanticCustomError(
            too_long_error_type,
            "{field_name} must be at most {max_length} characters",
            {"field_name": field_name, "max_length": max_length},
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


RotationTeamName = Annotated[str, BeforeValidator(_coerce_rotation_team_name)]
RotationSlotName = Annotated[str, BeforeValidator(_coerce_rotation_slot_name)]


def _validate_shift_duration_seconds(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("duration_seconds must be an integer or None")
    if value < SHIFT_STEP_SECONDS or value > MAX_SHIFT_DURATION_SECONDS:
        raise ValueError(f"duration_seconds must be between {SHIFT_STEP_SECONDS} and {MAX_SHIFT_DURATION_SECONDS}")
    if value % SHIFT_STEP_SECONDS != 0:
        raise ValueError(f"duration_seconds must be a multiple of {SHIFT_STEP_SECONDS} seconds")
    return value


ShiftDurationSeconds = Annotated[int | None, BeforeValidator(_validate_shift_duration_seconds)]


class _RotationLookupMixin(DataInputModel):
    """Validates that a rotation lookup provides exactly one selector (`rotation_id`, `alias`, or `channel_id`)."""

    @model_validator(mode="after")
    def _validate_rotation_selector(self) -> "_RotationLookupMixin":
        rotation_id = getattr(self, "rotation_id", None)
        alias = getattr(self, "alias", None)
        channel_id = getattr(self, "channel_id", None)
        server_id = getattr(self, "server_id", None)

        provided_count = sum(value is not None for value in (rotation_id, alias, channel_id))
        if provided_count == 0:
            raise ValueError("One of rotation_id, alias, or channel_id must be provided")
        if provided_count > 1:
            raise ValueError("Provide only one of rotation_id, alias, or channel_id")
        if (alias is not None or channel_id is not None) and server_id is None:
            raise ValueError("server_id is required when looking up a rotation by alias or channel_id")
        return self


class GetRotationInput(_RotationLookupMixin):
    """Validated input for fetching a rotation by UUID, `(server_id, alias)`, or `(server_id, channel_id)`."""

    server_id: SnowflakeId | None = None
    rotation_id: NormalizedUUID | None = None
    alias: PartyLookupAlias | None = None
    channel_id: SnowflakeId | None = None


class GetRotationsInput(DataInputModel):
    """Validated input parameters for listing and filtering server rotations."""

    server_id: SnowflakeId
    page: BigInt = 0
    page_size: PositiveBigInt = DEFAULT_ROTATION_PAGE_SIZE
    alias_prefix: PartyAliasPrefix = ""
    status: RotationStatusField | None = None


class GetRotationSummaryInput(_RotationLookupMixin):
    """Validated input parameters for fetching a compact rotation summary."""

    server_id: SnowflakeId
    rotation_id: NormalizedUUID | None = None
    alias: PartyLookupAlias | None = None
    channel_id: SnowflakeId | None = None
    member_user_id: SnowflakeId | None = None
    as_of_utc: UtcDatetime | None = None


class GetRotationTeamInspectorInput(_RotationLookupMixin):
    """Validated input parameters for fetching a rotation summary and single-team inspector slots."""

    server_id: SnowflakeId
    rotation_id: NormalizedUUID | None = None
    alias: PartyLookupAlias | None = None
    channel_id: SnowflakeId | None = None
    team_id: NormalizedUUID
    member_user_id: SnowflakeId | None = None
    as_of_utc: UtcDatetime | None = None


class GetRotationMembersInput(_RotationLookupMixin):
    """Validated input parameters for fetching paginated rotation roster members."""

    server_id: SnowflakeId
    rotation_id: NormalizedUUID | None = None
    alias: PartyLookupAlias | None = None
    channel_id: SnowflakeId | None = None
    page: BigInt = 0
    page_size: PositiveBigInt = DEFAULT_ROTATION_MEMBERS_PAGE_SIZE
    leaders_first: bool = True


class CreateRotationInput(DataInputModel):
    """Validated input parameters for creating a channel-bound rotation."""

    server_id: SnowflakeId
    name: PartyName
    alias: PartyAlias
    creator_id: SnowflakeId
    channel_id: SnowflakeId
    curr_time: UtcDatetime
    access: PartyAccessField = PartyAccess.PUBLIC
    description: PartyDescription = None
    role_id: SnowflakeId | None = None


class UpdateRotationInput(DataInputModel):
    """Validated input parameters for partially updating rotation metadata or channel binding."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    curr_time: UtcDatetime
    name: UnsetOrPartyName = UNSET
    alias: UnsetOrPartyAlias = UNSET
    access: UnsetOrPartyAccess = UNSET
    description: UnsetOrPartyDescription = UNSET
    role_id: SnowflakeId | UnsetType | None = UNSET
    channel_id: SnowflakeId | UnsetType = UNSET

    @property
    def has_metadata_changes(self) -> bool:
        """Returns True when at least one metadata field was explicitly provided."""
        return any(
            not isinstance(val, UnsetType)
            for val in (
                self.name,
                self.alias,
                self.access,
                self.description,
                self.role_id,
                self.channel_id,
            )
        )


class DeleteRotationInput(DataInputModel):
    """Validated input parameters for deleting a rotation."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId


class CreateRotationMembersInput(DataInputModel):
    """Validated input parameters for adding members to a rotation roster."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    user_ids: Annotated[UniqueSnowflakes, Field(min_length=1)]
    curr_time: UtcDatetime


class RemoveRotationMemberInput(DataInputModel):
    """Validated input parameters for removing a member from a rotation roster."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    user_id: SnowflakeId
    curr_time: UtcDatetime


class RotationLeadersInput(DataInputModel):
    """Validated input parameters for promoting or demoting rotation leaders."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    user_ids: Annotated[UniqueSnowflakes, Field(min_length=1)]
    curr_time: UtcDatetime


class GetRotationTeamsInput(DataInputModel):
    """Validated input parameters for listing teams in a rotation."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId


class GetRotationTeamSlotsInput(DataInputModel):
    """Validated input parameters for listing slot summaries for one team in a rotation."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    team_id: NormalizedUUID
    as_of_utc: UtcDatetime | None = None


class GetRotationSlotsInput(DataInputModel):
    """Validated input parameters for listing all teams and slots in a rotation."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId


class GetRotationSlotInput(DataInputModel):
    """Validated input parameters for fetching a single rotation slot with team and priorities."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    slot_id: NormalizedUUID


class SearchRotationTeamsInput(DataInputModel):
    """Validated input parameters for channel-scoped team autocomplete queries."""

    server_id: SnowflakeId
    channel_id: SnowflakeId
    query: str = ""
    limit: Annotated[int, Field(ge=1, le=MAX_ROTATION_TEAMS)] = MAX_ROTATION_TEAMS
    leader_user_id: SnowflakeId | None = None


class SearchRotationSlotsInput(DataInputModel):
    """Validated input parameters for channel-scoped slot autocomplete queries."""

    server_id: SnowflakeId
    channel_id: SnowflakeId
    query: str = ""
    limit: Annotated[int, Field(ge=1, le=MAX_TEAM_SLOTS)] = MAX_TEAM_SLOTS
    leader_user_id: SnowflakeId | None = None


class CreateRotationTeamInput(DataInputModel):
    """Validated input parameters for adding a team to a rotation."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    name: RotationTeamName
    curr_time: UtcDatetime


class RenameRotationTeamInput(DataInputModel):
    """Validated input parameters for renaming an existing rotation team."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    team_id: NormalizedUUID
    name: RotationTeamName
    curr_time: UtcDatetime


class DeleteRotationTeamInput(DataInputModel):
    """Validated input parameters for deleting a rotation team."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    team_id: NormalizedUUID
    curr_time: UtcDatetime


class CreateRotationSlotInput(DataInputModel):
    """Validated input parameters for adding a slot to a rotation team."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    team_id: NormalizedUUID
    name: RotationSlotName
    curr_time: UtcDatetime


class RenameRotationSlotInput(DataInputModel):
    """Validated input parameters for renaming an existing rotation slot."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    slot_id: NormalizedUUID
    name: RotationSlotName
    curr_time: UtcDatetime


class DeleteRotationSlotInput(DataInputModel):
    """Validated input parameters for deleting a rotation slot."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    slot_id: NormalizedUUID
    curr_time: UtcDatetime


class SetRotationSlotPrioritiesInput(DataInputModel):
    """Validated input parameters for atomically replacing a slot's priority member list."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    slot_id: NormalizedUUID
    user_ids: UniqueSnowflakes
    curr_time: UtcDatetime


def _coerce_iterable_to_tuple(value: object) -> tuple[object, ...]:
    return coerce_non_string_iterable(
        value,
        error_message="must be an iterable, not a single string, bytes, mapping, or non-iterable",
    )


def _dedupe_uuids_preserve_order(items: tuple[UUID, ...]) -> tuple[UUID, ...]:
    return tuple(dict.fromkeys(items))


UniqueUUIDTuple = Annotated[
    tuple[NormalizedUUID, ...],
    BeforeValidator(_coerce_iterable_to_tuple),
    AfterValidator(_dedupe_uuids_preserve_order),
]
ShiftEndUpdateTuple = Annotated[
    tuple[RotationShiftEndUpdate, ...],
    BeforeValidator(_coerce_iterable_to_tuple),
]
ShiftWriteTuple = Annotated[
    tuple[RotationShiftWrite, ...],
    BeforeValidator(_coerce_iterable_to_tuple),
]


class GetRotationSchedulingSnapshotInput(DataInputModel):
    """Validated input parameters for batch-loading a rotation scheduling snapshot."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    window_start_utc: UtcDatetime
    window_end_utc: UtcDatetime
    history_start_utc: UtcDatetime
    probe_end_utc: UtcDatetime

    @model_validator(mode="after")
    def _validate_window_bounds(self) -> "GetRotationSchedulingSnapshotInput":
        if self.window_end_utc <= self.window_start_utc:
            raise ValueError("window_end_utc must be after window_start_utc")
        if self.history_start_utc > self.window_start_utc:
            raise ValueError("history_start_utc must be on or before window_start_utc")
        if self.probe_end_utc < self.window_end_utc:
            raise ValueError("probe_end_utc must be on or after window_end_utc")
        return self


class GetRunningRotationsInput(DataInputModel):
    """Validated input parameters for listing all running rotations in a server."""

    server_id: SnowflakeId


class SyncRotationShiftsInput(DataInputModel):
    """Validated input parameters for applying a GiST-safe shift diff to a running rotation."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    curr_time: UtcDatetime
    horizon_end_utc: UtcDatetime | None = None
    delete_shift_ids: UniqueUUIDTuple = ()
    end_updates: ShiftEndUpdateTuple = ()
    new_shifts: ShiftWriteTuple = ()

    @model_validator(mode="after")
    def _validate_shift_diff(self) -> "SyncRotationShiftsInput":
        if self.horizon_end_utc is not None and self.horizon_end_utc <= self.curr_time:
            raise ValueError("horizon_end_utc must be after curr_time")
        # Reject duplicate or conflicting shift IDs before hitting PostgreSQL so diff ordering stays unambiguous.
        update_ids = [item.shift_id for item in self.end_updates]
        if len(set(update_ids)) != len(update_ids):
            raise ValueError("end_updates cannot contain duplicate shift_id values")
        if set(update_ids) & set(self.delete_shift_ids):
            raise ValueError("shift_id cannot appear in both delete_shift_ids and end_updates")
        return self


class StartRotationInput(DataInputModel):
    """Validated input parameters for starting a stopped rotation and materializing initial shifts."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    started_at: UtcDatetime
    horizon_end_utc: UtcDatetime
    new_shifts: ShiftWriteTuple = ()

    @model_validator(mode="after")
    def _validate_horizon(self) -> "StartRotationInput":
        if self.horizon_end_utc <= self.started_at:
            raise ValueError("horizon_end_utc must be after started_at")
        return self


class StopRotationInput(DataInputModel):
    """Validated input parameters for stopping a rotation and cleaning up active/future schedule state."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    curr_time: UtcDatetime
    allow_already_stopped: bool = False


class FindUserShiftOverlapInput(DataInputModel):
    """Validated input parameters for finding a server-wide overlapping shift for a user."""

    server_id: SnowflakeId
    user_id: SnowflakeId
    start_utc: UtcDatetime
    end_utc: UtcDatetime
    exclude_rotation_id: NormalizedUUID | None = None
    exclude_slot_ids: UniqueUUIDTuple = ()

    @model_validator(mode="after")
    def _validate_window(self) -> "FindUserShiftOverlapInput":
        if self.end_utc <= self.start_utc:
            raise ValueError("end_utc must be after start_utc")
        return self


class SetRotationSlotSeedInput(DataInputModel):
    """Validated input parameters for setting a pre-start seed on a stopped rotation slot."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    slot_id: NormalizedUUID
    user_id: SnowflakeId
    duration_seconds: ShiftDurationSeconds = None
    curr_time: UtcDatetime


class ClearRotationSlotSeedInput(DataInputModel):
    """Validated input parameters for clearing a pre-start seed on a stopped rotation slot."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    slot_id: NormalizedUUID
    curr_time: UtcDatetime


class ApplyRotationSlotAssignInput(DataInputModel):
    """Validated input parameters for manually assigning a player to a slot interval."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    slot_id: NormalizedUUID
    user_id: SnowflakeId
    start_utc: UtcDatetime
    end_utc: UtcDatetime
    curr_time: UtcDatetime

    @model_validator(mode="after")
    def _validate_shift_bounds(self) -> "ApplyRotationSlotAssignInput":
        if self.end_utc <= self.start_utc:
            raise ValueError("end_utc must be after start_utc")
        if self.end_utc - self.start_utc > timedelta(hours=MAX_SHIFT_DURATION_HOURS):
            raise ValueError(f"Shift duration cannot exceed {MAX_SHIFT_DURATION_HOURS} hours")
        return self


class ApplyRotationSlotUnassignInput(DataInputModel):
    """Validated input parameters for vacating a slot's contiguous shift chain from a target time."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    slot_id: NormalizedUUID
    target_utc: UtcDatetime
    is_now: bool
    curr_time: UtcDatetime


class ApplyRotationSlotSwapInput(DataInputModel):
    """Validated input parameters for immediately swapping active shift chains between two slots."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    slot_a_id: NormalizedUUID
    slot_b_id: NormalizedUUID
    curr_time: UtcDatetime

    @model_validator(mode="after")
    def _validate_distinct_slots(self) -> "ApplyRotationSlotSwapInput":
        if self.slot_a_id == self.slot_b_id:
            raise ValueError("slot_a_id and slot_b_id must be distinct")
        return self


class GetUserRotationsInput(DataInputModel):
    """Validated input parameters for listing rotations referencing a user."""

    user_id: SnowflakeId
    curr_time: UtcDatetime
    server_id: SnowflakeId | None = None


class GetGuildRotationRosterMembersInput(DataInputModel):
    """Validated input parameters for listing all permanent rotation roster members in a server."""

    server_id: SnowflakeId


class GetRotationScheduledHolderIdsInput(DataInputModel):
    """Validated input parameters for listing distinct users holding active or future shifts."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    curr_time: UtcDatetime


class VacateRotationShiftsForUsersInput(DataInputModel):
    """Validated input parameters for vacating active and upcoming shifts for target users."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    user_ids: Annotated[UniqueSnowflakes, Field(min_length=1)]
    curr_time: UtcDatetime


class MarkShiftCheckinPingedInput(DataInputModel):
    """Validated input parameters for marking a pending shift as pinged."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    shift_id: NormalizedUUID
    checkin_message_id: SnowflakeId
    curr_time: UtcDatetime


class ConfirmShiftCheckinInput(DataInputModel):
    """Validated input parameters for confirming a pinged handover check-in."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    shift_id: NormalizedUUID
    user_id: SnowflakeId
    curr_time: UtcDatetime


class DeclineShiftCheckinInput(DataInputModel):
    """Validated input parameters for declining a pinged handover check-in."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    shift_id: NormalizedUUID
    user_id: SnowflakeId
    curr_time: UtcDatetime


class AutoVacateUnconfirmedNoShowInput(DataInputModel):
    """Validated input parameters for auto-vacating an unconfirmed `seeking_fill` shift at T+15m."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    shift_id: NormalizedUUID
    curr_time: UtcDatetime


class GetUserCoverTargetChainInput(DataInputModel):
    """Validated input parameters for resolving a user's active or earliest upcoming shift chain."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    user_id: SnowflakeId
    curr_time: UtcDatetime
    horizon_end_utc: UtcDatetime

    @model_validator(mode="after")
    def _validate_horizon(self) -> "GetUserCoverTargetChainInput":
        if self.horizon_end_utc <= self.curr_time:
            raise ValueError("horizon_end_utc must be after curr_time")
        return self


class ReleaseShiftChainForCoverInput(DataInputModel):
    """Validated input parameters for releasing a future shift chain (`>= ceil_30m(now + 15m)`) for cover."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    slot_id: NormalizedUUID
    user_id: SnowflakeId
    effective_cutoff_utc: UtcDatetime
    chain_start_utc: UtcDatetime
    chain_end_utc: UtcDatetime
    curr_time: UtcDatetime

    @model_validator(mode="after")
    def _validate_bounds(self) -> "ReleaseShiftChainForCoverInput":
        if self.chain_end_utc <= self.chain_start_utc:
            raise ValueError("chain_end_utc must be after chain_start_utc")
        if self.effective_cutoff_utc < self.chain_start_utc or self.effective_cutoff_utc >= self.chain_end_utc:
            raise ValueError("effective_cutoff_utc must fall within [chain_start_utc, chain_end_utc)")
        return self


class PrepareSeekingFillTailInput(DataInputModel):
    """Validated input parameters for recording an opt-out and clearing the unlocked tail before recompute."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    slot_id: NormalizedUUID
    user_id: SnowflakeId
    opt_out_start_utc: UtcDatetime
    chain_end_utc: UtcDatetime
    tail_cutoff_utc: UtcDatetime
    reason: RotationOptOutReasonField
    curr_time: UtcDatetime

    @model_validator(mode="after")
    def _validate_bounds(self) -> "PrepareSeekingFillTailInput":
        if self.chain_end_utc <= self.opt_out_start_utc:
            raise ValueError("chain_end_utc must be after opt_out_start_utc")
        if self.reason not in (RotationOptOutReason.COVER_REQUESTED, RotationOptOutReason.CHECKIN_UNCONFIRMED):
            raise ValueError("reason must be cover_requested or checkin_unconfirmed")
        return self


class FinalizeSeekingFillInput(DataInputModel):
    """Validated input parameters for coalescing a `seeking_fill` shift and creating its 1:1 fill request."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    slot_id: NormalizedUUID
    user_id: SnowflakeId
    seeking_start_utc: UtcDatetime
    max_end_utc: UtcDatetime
    requested_by_user_id: SnowflakeId | None = None
    reason: RotationFillReasonField
    curr_time: UtcDatetime

    @model_validator(mode="after")
    def _validate_bounds(self) -> "FinalizeSeekingFillInput":
        if self.max_end_utc <= self.seeking_start_utc:
            raise ValueError("max_end_utc must be after seeking_start_utc")
        if self.reason not in (RotationFillReason.COVER_REQUESTED, RotationFillReason.CHECKIN_UNCONFIRMED):
            raise ValueError("reason must be cover_requested or checkin_unconfirmed")
        return self


class CreateOpenSlotFillRequestInput(DataInputModel):
    """Validated input parameters for creating or coalescing an open-slot (`shift_id IS NULL`) fill request."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    slot_id: NormalizedUUID
    gap_start_utc: UtcDatetime
    gap_end_utc: UtcDatetime
    reason: RotationFillReasonField
    requested_by_user_id: SnowflakeId | None = None
    curr_time: UtcDatetime

    @model_validator(mode="after")
    def _validate_bounds(self) -> "CreateOpenSlotFillRequestInput":
        if self.gap_end_utc <= self.gap_start_utc:
            raise ValueError("gap_end_utc must be after gap_start_utc")
        if self.reason not in (RotationFillReason.SLOT_VACATED, RotationFillReason.CHECKIN_DECLINED):
            raise ValueError("reason must be slot_vacated or checkin_declined")
        return self


class RecordFillEscalationBatchInput(DataInputModel):
    """Validated input parameters for recording a fill escalation ping batch."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    fill_request_id: NormalizedUUID
    pinged_user_ids: UniqueSnowflakes = ()
    prompt_message_id: SnowflakeId | None = None
    next_escalation_at: UtcDatetime | None = None
    curr_time: UtcDatetime


class KeepSeekingFillShiftInput(DataInputModel):
    """Validated input parameters for confirming a `seeking_fill` shift via `Keep Shift`."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    fill_request_id: NormalizedUUID
    user_id: SnowflakeId
    curr_time: UtcDatetime


class DropSeekingFillShiftInput(DataInputModel):
    """Validated input parameters for dropping a `seeking_fill` shift via `Drop Shift`."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    fill_request_id: NormalizedUUID
    curr_time: UtcDatetime


class ClaimRotationGapInput(DataInputModel):
    """Validated input parameters for claiming an open or `seeking_fill` rotation gap."""

    rotation_id: NormalizedUUID
    server_id: SnowflakeId
    user_id: SnowflakeId
    slot_id: NormalizedUUID
    fill_request_id: NormalizedUUID | None = None
    target_gap_start_utc: UtcDatetime | None = None
    requested_duration_seconds: ShiftDurationSeconds = None
    is_full: bool = False
    curr_time: UtcDatetime

    @model_validator(mode="after")
    def _validate_claim_target(self) -> "ClaimRotationGapInput":
        if self.fill_request_id is None and self.target_gap_start_utc is None:
            raise ValueError("Either fill_request_id or target_gap_start_utc must be provided")
        if self.is_full and self.requested_duration_seconds is not None:
            raise ValueError("requested_duration_seconds must be None when is_full is True")
        if not self.is_full and self.requested_duration_seconds is None:
            raise ValueError("requested_duration_seconds is required when is_full is False")
        return self
