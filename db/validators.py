from collections.abc import Iterable
from datetime import UTC, datetime
from uuid import UUID

from db.constants import EmbedColor, FameCardAction, FameSource
from utils.emoji import emoji_comparison_key, normalize_optional_emoji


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
