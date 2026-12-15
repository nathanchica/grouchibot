from typing import Annotated

from pydantic import Field, model_validator

from data.common.types import UNSET, UnsetType
from data.common.validators import (
    BigInt,
    DataInputModel,
    NormalizedUUID,
    PositiveBigInt,
    SnowflakeId,
    UniqueSnowflakes,
    UtcDatetime,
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
    RotationStatus,
)

RotationStatusField = Annotated[RotationStatus, str_enum_validator(RotationStatus)]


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
