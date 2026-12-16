from enum import StrEnum
from typing import Annotated

from pydantic import BeforeValidator, Field, model_validator
from pydantic_core import PydanticCustomError

from data.common.types import UNSET, UnsetType
from data.common.validators import (
    BigInt,
    DataInputModel,
    NormalizedUUID,
    PositiveBigInt,
    SnowflakeId,
    UniqueSnowflakes,
    UtcDatetime,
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
    MAX_TEAM_SLOTS,
    ROTATION_SLOT_NAME_MAX_LENGTH,
    ROTATION_TEAM_NAME_MAX_LENGTH,
    RotationStatus,
)

RotationStatusField = Annotated[RotationStatus, str_enum_validator(RotationStatus)]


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
