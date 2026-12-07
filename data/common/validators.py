import unicodedata
from collections.abc import Iterable
from datetime import timedelta
from enum import StrEnum
from typing import Final
from uuid import UUID

MIN_BIGINT: Final[int] = -(1 << 63)
MAX_BIGINT: Final[int] = (1 << 63) - 1


def normalize_snowflake(value: object, *, field_name: str = "id") -> int:
    """Validates and normalizes a positive Discord snowflake ID (`int` or digit `str`) to a Postgres BIGINT `int`."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field_name} must be a positive integer snowflake")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped or not stripped.isascii() or not stripped.isdigit():
            raise ValueError(f"{field_name} must be a positive integer snowflake, got {value!r}")
        parsed = int(stripped)
    else:
        raise ValueError(f"{field_name} must be a positive integer snowflake, got {value!r}")

    if parsed <= 0 or parsed > MAX_BIGINT:
        raise ValueError(f"{field_name} must be between 1 and {MAX_BIGINT}")
    return parsed


def normalize_optional_snowflake(value: object, *, field_name: str = "id") -> int | None:
    """Validates and normalizes an optional Discord snowflake ID, returning `None` if unset."""
    if value is None:
        return None
    return normalize_snowflake(value, field_name=field_name)


def normalize_snowflakes(
    values: Iterable[object],
    *,
    field_name: str = "id",
    param_name: str = "ids",
) -> list[int]:
    """Validates and deduplicates an iterable of Discord snowflake IDs while preserving order."""
    if isinstance(values, str | bytes) or not isinstance(values, Iterable):
        raise TypeError(
            f"{param_name} must be an iterable of snowflake IDs, not a single string, bytes, or non-iterable"
        )
    return list(dict.fromkeys(normalize_snowflake(item, field_name=field_name) for item in values))


def normalize_uuid(value: object, *, field_name: str = "id") -> UUID:
    """Validates and normalizes a `UUID` or UUID string to a `UUID` instance."""
    if isinstance(value, UUID):
        return value
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a valid UUID or UUID string")
    stripped = value.strip()
    try:
        return UUID(stripped)
    except ValueError as err:
        raise ValueError(f"{field_name} must be a valid UUID, got {value!r}") from err


def normalize_optional_uuid(value: object, *, field_name: str = "id") -> UUID | None:
    """Validates and normalizes an optional UUID, returning `None` if unset."""
    if value is None:
        return None
    return normalize_uuid(value, field_name=field_name)


def normalize_nonempty_str(value: object, *, field_name: str) -> str:
    """Strips and validates that `value` is a non-empty string."""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a non-empty string")
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} must be a non-empty string")
    return stripped


def normalize_optional_nonempty_str(value: object, *, field_name: str) -> str | None:
    """Strips and validates an optional non-empty string, returning `None` if unset."""
    if value is None:
        return None
    return normalize_nonempty_str(value, field_name=field_name)


def normalize_optional_source_id(value: object, *, field_name: str = "source_id") -> str | None:
    """Validates and normalizes an optional source identifier (`int` snowflake or non-empty `str`)."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a positive integer or non-empty string")
    if isinstance(value, int):
        if value <= 0 or value > MAX_BIGINT:
            raise ValueError(f"{field_name} must be between 1 and {MAX_BIGINT}")
        return str(value)
    return normalize_nonempty_str(value, field_name=field_name)


def strip_unsafe_chars(*, text: str) -> str:
    """Removes control characters (except whitespace) and Unicode `Cf` format chars except ZWJ (`U+200D`)."""
    cleaned_chars: list[str] = []
    for ch in text:
        category = unicodedata.category(ch)
        if category == "Cf" and ch != "\u200d":
            continue
        if category == "Cc" and not ch.isspace():
            continue
        cleaned_chars.append(ch)
    return "".join(cleaned_chars)


def _has_visible_chars(*, text: str) -> bool:
    return any(unicodedata.category(ch)[0] not in {"C", "Z", "M"} for ch in text)


def normalize_single_line(*, text: str) -> str | None:
    """Strips unsafe characters and collapses whitespace into single spaces, returning `None` if no visible chars."""
    cleaned = strip_unsafe_chars(text=text)
    collapsed = " ".join(cleaned.split())
    if not collapsed or not _has_visible_chars(text=collapsed):
        return None
    return collapsed


def validate_str_enum[E: StrEnum](value: object, *, enum_cls: type[E], field_name: str) -> E:
    """Validates and normalizes a string or `StrEnum` value against `enum_cls`."""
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


def validate_int(value: object, *, field_name: str) -> int:
    """Validates that `value` is a non-bool integer within PostgreSQL signed 64-bit BIGINT bounds."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer")
    if value < MIN_BIGINT or value > MAX_BIGINT:
        raise ValueError(f"{field_name} must be between {MIN_BIGINT} and {MAX_BIGINT}")
    return value


def validate_positive_int(value: object, *, field_name: str) -> int:
    """Validates that `value` is a strictly positive non-bool integer within BIGINT bounds."""
    validated = validate_int(value, field_name=field_name)
    if validated <= 0:
        raise ValueError(f"{field_name} must be positive")
    return validated


def validate_bool(value: object, *, field_name: str) -> bool:
    """Validates that `value` is strictly a `bool`."""
    if not isinstance(value, bool):
        raise ValueError(f"{field_name} must be a boolean")
    return value


def validate_positive_timedelta(value: object, *, field_name: str) -> timedelta:
    """Validates that `value` is a strictly positive `timedelta`."""
    if not isinstance(value, timedelta):
        raise ValueError(f"{field_name} must be a timedelta")
    if value <= timedelta(0):
        raise ValueError(f"{field_name} must be positive")
    return value
