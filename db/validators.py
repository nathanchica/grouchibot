import re
from collections.abc import Iterable
from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID

from db.constants import (
    PARTY_ALIAS_MAX_LENGTH,
    PARTY_BIO_MAX_LENGTH,
    PARTY_DESCRIPTION_MAX_LENGTH,
    PARTY_NAME_MAX_LENGTH,
    PARTY_RESERVED_ALIASES,
    EmbedColor,
    FameCardAction,
    FameSource,
    PartyAccess,
    PartyCategory,
    PartyMembershipType,
)
from db.errors import RoleOverlapError
from utils.emoji import emoji_comparison_key, normalize_optional_emoji
from utils.text import normalize_single_line

_PARTY_ALIAS_RE = re.compile(rf"[a-z0-9_-]{{1,{PARTY_ALIAS_MAX_LENGTH}}}")


def ensure_utc_datetime(value: datetime) -> datetime:
    """Normalizes a datetime to timezone-aware UTC (treating naive datetimes as UTC)."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def coerce_id_str(value: object) -> str:
    """Coerces a required ID value to a string while rejecting None and booleans."""
    if value is None or isinstance(value, bool):
        raise ValueError("ID must be a non-empty string")
    return str(value)


def normalize_discord_id(value: object, *, field_name: str = "id") -> str:
    """Validates and normalizes a Discord snowflake ID to a non-empty string."""
    if value is None or isinstance(value, bool):
        raise ValueError(f"{field_name} must be a non-empty string")
    normalized = str(value).strip()
    if not normalized:
        raise ValueError(f"{field_name} must be a non-empty string")
    return normalized


def normalize_optional_discord_id(value: object, *, field_name: str = "id") -> str | None:
    """Validates and normalizes an optional Discord snowflake ID, returning None if unset."""
    if value is None:
        return None
    return normalize_discord_id(value, field_name=field_name)


def normalize_discord_ids(
    user_ids: Iterable[str],
    *,
    field_name: str = "id",
    param_name: str = "ids",
) -> list[str]:
    """Validates and deduplicates an iterable of Discord snowflake ID strings, preserving order."""
    if isinstance(user_ids, str | bytes):
        raise TypeError(f"{param_name} must be an iterable of ID strings, not a single string or bytes")
    return list(dict.fromkeys(normalize_discord_id(item_id, field_name=field_name) for item_id in user_ids))


def normalize_role_ids(role_ids: Iterable[str]) -> list[str]:
    """Validates and deduplicates an iterable of Discord role ID strings."""
    return normalize_discord_ids(role_ids, field_name="role_id", param_name="role_ids")


def find_overlapping_role_ids(
    *,
    admin_role_ids: Iterable[str],
    blocked_role_ids: Iterable[str],
) -> list[str]:
    """Returns deduplicated role IDs present in both `admin_role_ids` and `blocked_role_ids`, preserving admin order."""
    normalized_admin = normalize_role_ids(admin_role_ids)
    normalized_blocked_set = set(normalize_role_ids(blocked_role_ids))
    return [role_id for role_id in normalized_admin if role_id in normalized_blocked_set]


def ensure_disjoint_role_ids(
    *,
    admin_role_ids: Iterable[str],
    blocked_role_ids: Iterable[str],
) -> None:
    """Raises `RoleOverlapError` if `admin_role_ids` and `blocked_role_ids` share any role IDs."""
    overlapping = find_overlapping_role_ids(
        admin_role_ids=admin_role_ids,
        blocked_role_ids=blocked_role_ids,
    )
    if overlapping:
        raise RoleOverlapError(overlapping_role_ids=overlapping)


def validate_fame_source(value: object) -> FameSource:
    """Validates and normalizes a fame transaction source name to a FameSource enum member."""
    if isinstance(value, FameSource):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        try:
            return FameSource(normalized)
        except ValueError as err:
            valid = ", ".join(source.value for source in FameSource)
            raise ValueError(f"Unsupported fame source {value!r}. Must be one of: {valid}") from err
    valid = ", ".join(source.value for source in FameSource)
    raise ValueError(f"source must be a source name string ({valid}), got {value!r}")


def validate_fame_card_id(value: object) -> str:
    """Validates and normalizes a fame card identifier to a 32-character lowercase UUID hex string."""
    if isinstance(value, UUID):
        return value.hex
    if not isinstance(value, str):
        raise ValueError("card_id must be a valid UUID string")
    normalized = value.strip()
    try:
        return UUID(normalized).hex
    except ValueError as err:
        raise ValueError(f"card_id must be a valid UUID string, got {value!r}") from err


def validate_fame_card_action(value: object) -> FameCardAction:
    """Validates and normalizes a fame card action name."""
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized == "raise":
            return "raise"
    raise ValueError(f"Unsupported fame card action {value!r}. Must be 'raise'")


def ensure_distinct_fame_emojis(
    *,
    fame_emoji_id: str | None,
    defame_emoji_id: str | None,
) -> None:
    """Raises ValueError if both emojis are configured and resolve to the same comparison key."""
    if (
        fame_emoji_id is not None
        and defame_emoji_id is not None
        and emoji_comparison_key(fame_emoji_id) == emoji_comparison_key(defame_emoji_id)
    ):
        raise ValueError("fame_emoji_id and defame_emoji_id must be different")


def validate_fame_emoji_ids(
    *,
    fame_emoji_id: str | None = None,
    defame_emoji_id: str | None = None,
) -> tuple[str | None, str | None]:
    """Normalizes optional fame/defame emojis (custom ID or Unicode) and ensures they do not collide."""
    normalized_fame = normalize_optional_emoji(fame_emoji_id, field_name="fame_emoji_id")
    normalized_defame = normalize_optional_emoji(defame_emoji_id, field_name="defame_emoji_id")
    ensure_distinct_fame_emojis(fame_emoji_id=normalized_fame, defame_emoji_id=normalized_defame)
    return normalized_fame, normalized_defame


def validate_embed_color(embed_color: object) -> EmbedColor:
    """Validates and normalizes an embed color preset name to an EmbedColor enum member."""
    if isinstance(embed_color, EmbedColor):
        return embed_color
    if isinstance(embed_color, str):
        normalized = embed_color.strip().lower()
        try:
            return EmbedColor(normalized)
        except ValueError as err:
            valid = ", ".join(color.value for color in EmbedColor)
            raise ValueError(f"Unsupported embed_color {embed_color!r}. Must be one of: {valid}") from err
    valid = ", ".join(color.value for color in EmbedColor)
    raise ValueError(f"embed_color must be a color name string ({valid}), got {embed_color!r}")


def _validate_str_enum[E: StrEnum](value: object, *, enum_cls: type[E], field_name: str) -> E:
    """Validates and normalizes a string or StrEnum value against `enum_cls`."""
    if isinstance(value, enum_cls):
        return value
    valid = ", ".join(member.value for member in enum_cls)
    if isinstance(value, str):
        normalized = value.strip().lower()
        try:
            return enum_cls(normalized)
        except ValueError as err:
            raise ValueError(f"Unsupported {field_name} {value!r}. Must be one of: {valid}") from err
    raise ValueError(f"{field_name} must be a string ({valid}), got {value!r}")


def validate_party_category(value: object) -> PartyCategory:
    """Validates and normalizes a party category to a PartyCategory enum member."""
    return _validate_str_enum(value, enum_cls=PartyCategory, field_name="category")


def validate_party_access(value: object) -> PartyAccess:
    """Validates and normalizes a party access mode to a PartyAccess enum member."""
    return _validate_str_enum(value, enum_cls=PartyAccess, field_name="access")


def validate_party_membership_type(value: object) -> PartyMembershipType:
    """Validates and normalizes a party membership type to a PartyMembershipType enum member."""
    return _validate_str_enum(value, enum_cls=PartyMembershipType, field_name="membership_type")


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
    """Validates and lowercases a party alias (`^[a-z0-9_-]{1,8}$`), optionally rejecting reserved keywords."""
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


def _normalize_optional_party_text(value: object, *, field_name: str, max_length: int) -> str | None:
    """Validates and single-line normalizes an optional bounded party text field."""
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
