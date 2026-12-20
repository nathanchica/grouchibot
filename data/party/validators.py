import re
from collections.abc import Sequence
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated, Self

from pydantic import BeforeValidator, Field, TypeAdapter, model_validator

from data.common.validators import (
    BigInt,
    DataInputModel,
    NormalizedUUID,
    PositiveBigInt,
    SnowflakeId,
    UniqueSnowflakes,
    UtcDatetime,
    build_field_error,
    ensure_utc_datetime,
    normalize_single_line,
    str_enum_validator,
    unset_aware_before_validator,
)
from data.party.constants import (
    DEFAULT_PARTY_MEMBERS_PAGE_SIZE,
    DEFAULT_PARTY_PAGE_SIZE,
    DEFAULT_TEMP_PARTY_DURATION,
    MAX_TEMP_PARTY_SECONDS,
    MIN_TEMP_PARTY_SECONDS,
    PARTY_ALIAS_MAX_LENGTH,
    PARTY_ALIAS_PATTERN,
    PARTY_BIO_MAX_LENGTH,
    PARTY_DESCRIPTION_MAX_LENGTH,
    PARTY_NAME_MAX_LENGTH,
    PARTY_RESERVED_ALIASES,
    PartyAccess,
    PartyCategory,
    PartyKind,
    PartyMembershipType,
)
from data.party.types import (
    CreatePartyMemberInput,
    PartyMembershipUpdate,
    PermanentMembership,
    TemporaryMembership,
)
from utils.duration import InvalidDurationError, parse_duration
from utils.types import UNSET, UnsetType
from utils.validation import is_datetime

_PARTY_ALIAS_RE = re.compile(PARTY_ALIAS_PATTERN)


class PartyFieldErrorType(StrEnum):
    """Structured `PydanticCustomError` error types for shared party and rotation metadata fields."""

    NAME_MISSING = "party_name_missing"
    NAME_TOO_LONG = "party_name_too_long"
    ALIAS_MISSING = "party_alias_missing"
    ALIAS_INVALID_FORMAT = "party_alias_invalid_format"
    ALIAS_RESERVED = "party_alias_reserved"
    DESCRIPTION_TOO_LONG = "party_description_too_long"
    BIO_TOO_LONG = "party_bio_too_long"
    DURATION_INVALID = "party_duration_invalid"


def _coerce_party_name(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("name must be a string")
    normalized = normalize_single_line(text=value)
    if normalized is None:
        raise build_field_error(
            error_type=PartyFieldErrorType.NAME_MISSING,
            message_template="name must be between 1 and {max_length} characters",
            context={"max_length": PARTY_NAME_MAX_LENGTH},
        )
    if len(normalized) > PARTY_NAME_MAX_LENGTH:
        raise build_field_error(
            error_type=PartyFieldErrorType.NAME_TOO_LONG,
            message_template="name must be at most {max_length} characters",
            context={"max_length": PARTY_NAME_MAX_LENGTH},
        )
    return normalized


def _coerce_party_alias_value(value: object, *, allow_reserved: bool) -> str:
    if not isinstance(value, str):
        raise ValueError("alias must be a string")
    normalized = value.strip().lower()
    if not normalized:
        raise build_field_error(
            error_type=PartyFieldErrorType.ALIAS_MISSING,
            message_template=(
                "alias must be 1 to {max_length} characters using only letters, numbers, hyphens, and underscores"
            ),
            context={"max_length": PARTY_ALIAS_MAX_LENGTH},
        )
    if not _PARTY_ALIAS_RE.fullmatch(normalized):
        raise build_field_error(
            error_type=PartyFieldErrorType.ALIAS_INVALID_FORMAT,
            message_template=(
                "alias must be 1 to {max_length} characters using only letters, numbers, hyphens, and underscores"
            ),
            context={"alias": normalized, "max_length": PARTY_ALIAS_MAX_LENGTH},
        )
    if not allow_reserved and normalized in PARTY_RESERVED_ALIASES:
        raise build_field_error(
            error_type=PartyFieldErrorType.ALIAS_RESERVED,
            message_template="alias '{alias}' is reserved and cannot be used",
            context={"alias": normalized},
        )
    return normalized


def _coerce_party_alias(value: object) -> str:
    return _coerce_party_alias_value(value, allow_reserved=False)


def _coerce_party_lookup_alias(value: object) -> str:
    return _coerce_party_alias_value(value, allow_reserved=True)


def _coerce_party_alias_prefix(value: object) -> str | None:
    if not isinstance(value, str):
        raise ValueError("alias_prefix must be a string")
    normalized = value.strip().lower()
    if not normalized:
        return ""
    if not _PARTY_ALIAS_RE.fullmatch(normalized):
        return None
    return normalized


def _coerce_party_exclude_alias(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("exclude_alias must be a string or None")
    normalized = value.strip().lower()
    if not normalized or not _PARTY_ALIAS_RE.fullmatch(normalized):
        return None
    return normalized


def _coerce_optional_party_text(
    value: object,
    *,
    field_name: str,
    max_length: int,
    too_long_error_type: PartyFieldErrorType,
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string or None")
    normalized = normalize_single_line(text=value)
    if normalized is None:
        return None
    if len(normalized) > max_length:
        raise build_field_error(
            error_type=too_long_error_type,
            message_template="{field_name} must be at most {max_length} characters",
            context={"field_name": field_name, "max_length": max_length},
        )
    return normalized


def _coerce_party_description(value: object) -> str | None:
    return _coerce_optional_party_text(
        value,
        field_name="description",
        max_length=PARTY_DESCRIPTION_MAX_LENGTH,
        too_long_error_type=PartyFieldErrorType.DESCRIPTION_TOO_LONG,
    )


def _coerce_party_bio(value: object) -> str | None:
    return _coerce_optional_party_text(
        value,
        field_name="bio",
        max_length=PARTY_BIO_MAX_LENGTH,
        too_long_error_type=PartyFieldErrorType.BIO_TOO_LONG,
    )


def coerce_party_temp_duration(value: object) -> timedelta:
    """Parses a temporary party membership duration (1m-5y), defaulting blank/None to 30 minutes."""
    if value is None:
        return DEFAULT_TEMP_PARTY_DURATION
    if not isinstance(value, str):
        raise ValueError("duration must be a string or None")
    if not value.strip():
        return DEFAULT_TEMP_PARTY_DURATION

    try:
        return parse_duration(
            raw_duration=value,
            min_seconds=MIN_TEMP_PARTY_SECONDS,
            max_seconds=MAX_TEMP_PARTY_SECONDS,
        )
    except InvalidDurationError as err:
        raise build_field_error(
            error_type=PartyFieldErrorType.DURATION_INVALID,
            message_template="invalid temporary party duration",
            context={
                "code": err.code.value,
                "raw_value": err.context.raw_value,
                "min_seconds": err.context.min_seconds,
                "max_seconds": err.context.max_seconds,
            },
        ) from err


PartyCategoryField = Annotated[PartyCategory, str_enum_validator(PartyCategory)]
PartyAccessField = Annotated[PartyAccess, str_enum_validator(PartyAccess)]
PartyKindField = Annotated[PartyKind, str_enum_validator(PartyKind)]
PartyMembershipTypeField = Annotated[PartyMembershipType, str_enum_validator(PartyMembershipType)]
PartyName = Annotated[str, BeforeValidator(_coerce_party_name)]
PartyAlias = Annotated[str, BeforeValidator(_coerce_party_alias)]
PartyLookupAlias = Annotated[str, BeforeValidator(_coerce_party_lookup_alias)]
PartyAliasPrefix = Annotated[str | None, BeforeValidator(_coerce_party_alias_prefix)]
PartyExcludeAlias = Annotated[str | None, BeforeValidator(_coerce_party_exclude_alias)]
PartyDescription = Annotated[str | None, BeforeValidator(_coerce_party_description)]
PartyBio = Annotated[str | None, BeforeValidator(_coerce_party_bio)]
PartyTempDuration = Annotated[timedelta, BeforeValidator(coerce_party_temp_duration)]

UnsetOrPartyName = Annotated[str | UnsetType, unset_aware_before_validator(_coerce_party_name)]
UnsetOrPartyAlias = Annotated[str | UnsetType, unset_aware_before_validator(_coerce_party_alias)]
UnsetOrPartyCategory = Annotated[PartyCategory | UnsetType, str_enum_validator(PartyCategory, allow_unset=True)]
UnsetOrPartyAccess = Annotated[PartyAccess | UnsetType, str_enum_validator(PartyAccess, allow_unset=True)]
UnsetOrPartyDescription = Annotated[
    str | UnsetType | None,
    unset_aware_before_validator(_coerce_party_description),
]
UnsetOrPartyBio = Annotated[
    str | UnsetType | None,
    unset_aware_before_validator(_coerce_party_bio),
]

_PARTY_CATEGORY_ADAPTER = TypeAdapter(PartyCategoryField)


def _coerce_party_categories(value: object) -> list[PartyCategory]:
    if isinstance(value, str | bytes) or not isinstance(value, Sequence):
        raise ValueError("categories must be a sequence of PartyCategory values, not a string")
    return list(dict.fromkeys(_PARTY_CATEGORY_ADAPTER.validate_python(cat) for cat in value))


PartyCategoryList = Annotated[list[PartyCategory], BeforeValidator(_coerce_party_categories)]


class NormalizedPartyMemberInput(DataInputModel):
    """Validated and normalized payload for creating a party member row."""

    user_id: SnowflakeId
    membership_type: PartyMembershipTypeField = PartyMembershipType.PERMANENT
    bio: PartyBio = None
    expires_at: UtcDatetime | None = None

    @model_validator(mode="after")
    def _validate_expiration(self) -> Self:
        if self.membership_type == PartyMembershipType.PERMANENT:
            if self.expires_at is not None:
                raise ValueError("Permanent party members cannot have expires_at")
        else:
            if self.expires_at is None:
                raise ValueError("Temporary party members must have expires_at")
        return self


def _coerce_party_member_inputs(value: object) -> list[NormalizedPartyMemberInput]:
    if isinstance(value, str | bytes) or not isinstance(value, Sequence):
        raise ValueError("members must be a sequence of CreatePartyMemberInput entries")
    if not value:
        raise ValueError("members must contain at least one entry")

    normalized_by_user: dict[int, NormalizedPartyMemberInput] = {}
    for item in value:
        if not isinstance(item, CreatePartyMemberInput):
            raise ValueError(f"Expected CreatePartyMemberInput, got {type(item).__name__}")
        normalized = NormalizedPartyMemberInput(
            user_id=item.user_id,
            membership_type=item.membership_type,
            bio=item.bio,
            expires_at=item.expires_at,
        )
        if normalized.user_id not in normalized_by_user:
            normalized_by_user[normalized.user_id] = normalized
    return list(normalized_by_user.values())


NormalizedPartyMemberInputs = Annotated[list[NormalizedPartyMemberInput], BeforeValidator(_coerce_party_member_inputs)]


def _coerce_membership_update(value: object) -> PartyMembershipUpdate:
    if isinstance(value, PermanentMembership):
        return value
    if isinstance(value, TemporaryMembership):
        if not is_datetime(value.expires_at):
            raise ValueError("expires_at must be a datetime")
        expires_at = ensure_utc_datetime(value.expires_at)
        return TemporaryMembership(expires_at=expires_at)
    raise ValueError("membership must be PermanentMembership, TemporaryMembership, or UNSET")


PartyMembershipUpdateField = Annotated[PartyMembershipUpdate, BeforeValidator(_coerce_membership_update)]


class _PartyLookupMixin(DataInputModel):
    @model_validator(mode="after")
    def _validate_party_selector(self) -> Self:
        party_id = getattr(self, "party_id", None)
        alias = getattr(self, "alias", None)
        server_id = getattr(self, "server_id", None)
        if party_id is not None and alias is not None:
            raise ValueError("Provide either party_id or alias, not both")
        if party_id is None and alias is None:
            raise ValueError("Either party_id or alias must be provided")
        if alias is not None and server_id is None:
            raise ValueError("server_id is required when looking up a party by alias")
        return self


class GetPartyInput(_PartyLookupMixin):
    """Validated input parameters for fetching a party by UUID or `(server_id, alias)`."""

    curr_time: UtcDatetime
    server_id: SnowflakeId | None = None
    party_id: NormalizedUUID | None = None
    alias: PartyLookupAlias | None = None
    include_expired: bool = False


class GetPartiesInput(DataInputModel):
    """Validated input parameters for listing and filtering server parties."""

    server_id: SnowflakeId
    curr_time: UtcDatetime
    page: BigInt = 0
    page_size: PositiveBigInt = DEFAULT_PARTY_PAGE_SIZE
    categories: PartyCategoryList | None = None
    alias_prefix: PartyAliasPrefix = ""
    exclude_alias: PartyExcludeAlias = None
    member_user_id: SnowflakeId | None = None
    leader_user_id: SnowflakeId | None = None
    party_kind: PartyKindField | None = PartyKind.STANDARD


class GetPartySummaryInput(_PartyLookupMixin):
    """Validated input parameters for fetching a compact party summary."""

    server_id: SnowflakeId
    curr_time: UtcDatetime
    party_id: NormalizedUUID | None = None
    alias: PartyLookupAlias | None = None


class GetPartyMembersInput(_PartyLookupMixin):
    """Validated input parameters for fetching paginated party members."""

    server_id: SnowflakeId
    curr_time: UtcDatetime
    party_id: NormalizedUUID | None = None
    alias: PartyLookupAlias | None = None
    page: BigInt = 0
    page_size: PositiveBigInt = DEFAULT_PARTY_MEMBERS_PAGE_SIZE
    include_expired: bool = False
    leaders_first: bool = True


class GetPartyRoleSnapshotInput(DataInputModel):
    """Validated input parameters for fetching a party role reconciliation snapshot."""

    party_id: NormalizedUUID
    server_id: SnowflakeId
    curr_time: UtcDatetime
    user_ids: UniqueSnowflakes | None = None


class GetPartyRoleIdsInput(DataInputModel):
    """Validated input parameters for listing managed party role IDs in a server."""

    server_id: SnowflakeId
    role_ids: UniqueSnowflakes | None = None


class CreatePartyInput(DataInputModel):
    """Validated input parameters for creating a server party."""

    server_id: SnowflakeId
    name: PartyName
    alias: PartyAlias
    category: PartyCategoryField
    creator_id: SnowflakeId
    curr_time: UtcDatetime
    access: PartyAccessField = PartyAccess.PUBLIC
    description: PartyDescription = None
    creator_bio: PartyBio = None
    role_id: SnowflakeId | None = None
    channel_id: SnowflakeId | None = None


class UpdatePartyInput(DataInputModel):
    """Validated input parameters for partially updating party metadata."""

    party_id: NormalizedUUID
    server_id: SnowflakeId
    curr_time: UtcDatetime
    name: UnsetOrPartyName = UNSET
    alias: UnsetOrPartyAlias = UNSET
    category: UnsetOrPartyCategory = UNSET
    access: UnsetOrPartyAccess = UNSET
    description: UnsetOrPartyDescription = UNSET
    role_id: SnowflakeId | UnsetType | None = UNSET
    channel_id: SnowflakeId | UnsetType | None = UNSET

    @property
    def has_metadata_changes(self) -> bool:
        """Returns True when at least one metadata field was explicitly provided."""
        return any(
            not isinstance(val, UnsetType)
            for val in (
                self.name,
                self.alias,
                self.category,
                self.access,
                self.description,
                self.role_id,
                self.channel_id,
            )
        )


class DeletePartyInput(DataInputModel):
    """Validated input parameters for deleting a party."""

    party_id: NormalizedUUID
    server_id: SnowflakeId


class CreatePartyMembersInput(DataInputModel):
    """Validated input parameters for adding members to a party."""

    party_id: NormalizedUUID
    server_id: SnowflakeId
    members: NormalizedPartyMemberInputs
    curr_time: UtcDatetime

    @model_validator(mode="after")
    def _validate_future_expirations(self) -> Self:
        for item in self.members:
            if item.expires_at is not None and item.expires_at <= self.curr_time:
                raise ValueError("expires_at must be in the future")
        return self


class UpdatePartyMemberInput(DataInputModel):
    """Validated input parameters for updating an active party member."""

    party_id: NormalizedUUID
    server_id: SnowflakeId
    user_id: SnowflakeId
    curr_time: UtcDatetime
    membership: PartyMembershipUpdateField | UnsetType = UNSET
    bio: UnsetOrPartyBio = UNSET

    @model_validator(mode="after")
    def _validate_future_expiration(self) -> Self:
        if isinstance(self.membership, TemporaryMembership) and self.membership.expires_at <= self.curr_time:
            raise ValueError("expires_at must be in the future")
        return self

    def resolved_membership(self) -> tuple[PartyMembershipType | UnsetType, datetime | UnsetType | None]:
        """Returns `(membership_type, expires_at)` with `UNSET` preserved when omitted."""
        if isinstance(self.membership, UnsetType):
            return UNSET, UNSET
        if isinstance(self.membership, PermanentMembership):
            return PartyMembershipType.PERMANENT, None
        return PartyMembershipType.TEMPORARY, self.membership.expires_at

    @property
    def has_changes(self) -> bool:
        """Returns True when either membership or bio was explicitly provided."""
        return not isinstance(self.membership, UnsetType) or not isinstance(self.bio, UnsetType)


class DeletePartyMemberInput(DataInputModel):
    """Validated input parameters for removing a member from a party."""

    party_id: NormalizedUUID
    server_id: SnowflakeId
    user_id: SnowflakeId
    curr_time: UtcDatetime


class PartyLeadersInput(DataInputModel):
    """Validated input parameters for adding or removing party leaders."""

    party_id: NormalizedUUID
    server_id: SnowflakeId
    user_ids: Annotated[UniqueSnowflakes, Field(min_length=1)]
    curr_time: UtcDatetime


class DeleteExpiredPartyMembersInput(DataInputModel):
    """Validated input parameters for pruning expired temporary party members."""

    curr_time: UtcDatetime
    server_id: SnowflakeId | None = None
    party_id: NormalizedUUID | None = None


class MovePartyMemberInput(DataInputModel):
    """Validated input parameters for atomically moving a member between two parties."""

    from_party_id: NormalizedUUID
    to_party_id: NormalizedUUID
    server_id: SnowflakeId
    user_id: SnowflakeId
    curr_time: UtcDatetime

    @model_validator(mode="after")
    def _validate_distinct_parties(self) -> Self:
        if self.from_party_id == self.to_party_id:
            raise ValueError("from_party_id and to_party_id must be different")
        return self
