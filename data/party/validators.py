import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from data.common.clock import ensure_utc_datetime, utc_now
from data.common.types import SnowflakeInput, UUIDInput
from data.common.validators import (
    normalize_optional_snowflake,
    normalize_single_line,
    normalize_snowflake,
    normalize_uuid,
    validate_str_enum,
)
from data.party.constants import (
    PARTY_ALIAS_MAX_LENGTH,
    PARTY_ALIAS_PATTERN,
    PARTY_BIO_MAX_LENGTH,
    PARTY_DESCRIPTION_MAX_LENGTH,
    PARTY_NAME_MAX_LENGTH,
    PARTY_RESERVED_ALIASES,
    PartyAccess,
    PartyCategory,
    PartyMembershipType,
)
from data.party.types import (
    CreatePartyMemberInput,
    PartyMembershipUpdate,
    PermanentMembership,
    TemporaryMembership,
)

_PARTY_ALIAS_RE = re.compile(PARTY_ALIAS_PATTERN)


@dataclass(frozen=True, slots=True)
class NormalizedPartyMemberInput:
    """Validated and normalized payload for creating a party member row."""

    user_id: int
    membership_type: PartyMembershipType
    bio: str | None
    expires_at: datetime | None


def validate_party_category(value: object) -> PartyCategory:
    """Validates and normalizes a party category value to `PartyCategory`."""
    return validate_str_enum(value, enum_cls=PartyCategory, field_name="category")


def validate_party_access(value: object) -> PartyAccess:
    """Validates and normalizes a party access value to `PartyAccess`."""
    return validate_str_enum(value, enum_cls=PartyAccess, field_name="access")


def validate_party_membership_type(value: object) -> PartyMembershipType:
    """Validates and normalizes a party membership type value to `PartyMembershipType`."""
    return validate_str_enum(value, enum_cls=PartyMembershipType, field_name="membership_type")


def validate_party_name(value: object) -> str:
    """Validates and single-line normalizes a required party display name (1-50 chars)."""
    if not isinstance(value, str):
        raise ValueError("name must be a string")
    normalized = normalize_single_line(text=value)
    if normalized is None:
        raise ValueError(f"name must be between 1 and {PARTY_NAME_MAX_LENGTH} characters")
    if len(normalized) > PARTY_NAME_MAX_LENGTH:
        raise ValueError(f"name must be at most {PARTY_NAME_MAX_LENGTH} characters")
    return normalized


def validate_party_alias(value: object, *, allow_reserved: bool = False) -> str:
    """Validates and lowercases a party alias (`^[a-z0-9_-]{1,8}$`), optionally rejecting reserved words."""
    if not isinstance(value, str):
        raise ValueError("alias must be a string")
    normalized = value.strip().lower()
    if not _PARTY_ALIAS_RE.fullmatch(normalized):
        raise ValueError(
            f"alias must be 1 to {PARTY_ALIAS_MAX_LENGTH} characters "
            "using only letters, numbers, hyphens, and underscores"
        )
    if not allow_reserved and normalized in PARTY_RESERVED_ALIASES:
        raise ValueError(f"alias {normalized!r} is reserved and cannot be used")
    return normalized


def validate_party_alias_prefix(value: object) -> str | None:
    """Normalizes an alias search prefix; returns `""` if empty or `None` if syntactically impossible."""
    if not isinstance(value, str):
        raise ValueError("alias_prefix must be a string")
    normalized = value.strip().lower()
    if not normalized:
        return ""
    if not _PARTY_ALIAS_RE.fullmatch(normalized):
        return None
    return normalized


def _normalize_optional_party_text(value: object, *, field_name: str, max_length: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string or None")
    normalized = normalize_single_line(text=value)
    if normalized is None:
        return None
    if len(normalized) > max_length:
        raise ValueError(f"{field_name} must be at most {max_length} characters")
    return normalized


def validate_party_description(value: object) -> str | None:
    """Validates and single-line normalizes an optional party description (max 50 chars)."""
    return _normalize_optional_party_text(
        value,
        field_name="description",
        max_length=PARTY_DESCRIPTION_MAX_LENGTH,
    )


def validate_party_bio(value: object) -> str | None:
    """Validates and single-line normalizes an optional party member bio (max 50 chars)."""
    return _normalize_optional_party_text(
        value,
        field_name="bio",
        max_length=PARTY_BIO_MAX_LENGTH,
    )


def normalize_create_party_member_inputs(
    *,
    members: Sequence[CreatePartyMemberInput],
) -> list[NormalizedPartyMemberInput]:
    """Validates, normalizes, and deduplicates `CreatePartyMemberInput` specs."""
    if isinstance(members, str | bytes) or not isinstance(members, Sequence):
        raise TypeError("members must be a sequence of CreatePartyMemberInput entries")
    if not members:
        raise ValueError("members must contain at least one entry")

    now = utc_now()
    normalized_by_user: dict[int, NormalizedPartyMemberInput] = {}
    for item in members:
        if not isinstance(item, CreatePartyMemberInput):
            raise TypeError(f"Expected CreatePartyMemberInput, got {type(item).__name__}")
        user_id = normalize_snowflake(item.user_id, field_name="user_id")
        membership_type = validate_party_membership_type(item.membership_type)
        bio = validate_party_bio(item.bio)

        if membership_type == PartyMembershipType.PERMANENT:
            if item.expires_at is not None:
                raise ValueError("Permanent party members cannot have expires_at")
            expires_at: datetime | None = None
        else:
            if item.expires_at is None:
                raise ValueError("Temporary party members must have expires_at")
            expires_at = ensure_utc_datetime(item.expires_at)
            if expires_at <= now:
                raise ValueError("expires_at must be in the future")

        if user_id not in normalized_by_user:
            normalized_by_user[user_id] = NormalizedPartyMemberInput(
                user_id=user_id,
                membership_type=membership_type,
                bio=bio,
                expires_at=expires_at,
            )

    return list(normalized_by_user.values())


def normalize_party_membership_update(
    *,
    membership: PartyMembershipUpdate,
) -> tuple[PartyMembershipType, datetime | None]:
    """Validates and converts a coupled `PartyMembershipUpdate` into `(membership_type, expires_at)`."""
    if isinstance(membership, PermanentMembership):
        return PartyMembershipType.PERMANENT, None
    if isinstance(membership, TemporaryMembership):
        expires_at = ensure_utc_datetime(membership.expires_at)
        if expires_at <= utc_now():
            raise ValueError("expires_at must be in the future")
        return PartyMembershipType.TEMPORARY, expires_at
    raise TypeError("membership must be PermanentMembership, TemporaryMembership, or UNSET")


def resolve_party_lookup_args(
    *,
    server_id: SnowflakeInput | None,
    party_id: UUIDInput | None,
    alias: str | None,
    require_server_id: bool = True,
) -> tuple[int | None, UUID | None, str | None]:
    """Validates and normalizes `(server_id, party_id, alias)` lookup parameters."""
    if party_id is not None and alias is not None:
        raise ValueError("Provide either party_id or alias, not both")
    if party_id is None and alias is None:
        raise ValueError("Either party_id or alias must be provided")

    if alias is not None:
        if server_id is None:
            raise ValueError("server_id is required when looking up a party by alias")
        return (
            normalize_snowflake(server_id, field_name="server_id"),
            None,
            validate_party_alias(alias, allow_reserved=True),
        )

    normalized_party_id = normalize_uuid(party_id, field_name="party_id")
    if require_server_id:
        if server_id is None:
            raise ValueError("server_id is required")
        normalized_server_id: int | None = normalize_snowflake(server_id, field_name="server_id")
    else:
        normalized_server_id = normalize_optional_snowflake(server_id, field_name="server_id")
    return normalized_server_id, normalized_party_id, None
