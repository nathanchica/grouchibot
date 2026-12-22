import math
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Final, LiteralString, cast
from uuid import UUID

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints
from pydantic_core import PydanticCustomError

from utils.constants import MAX_BIGINT, MIN_BIGINT
from utils.emoji import normalize_emoji
from utils.types import UnsetType
from utils.validation import is_datetime, is_strict_int, is_strict_number


def ensure_utc_datetime(value: datetime) -> datetime:
    """Normalizes a datetime to timezone-aware UTC (treating naive datetimes as UTC).

    Args:
        value: Datetime instance to normalize.

    Returns:
        Timezone-aware UTC `datetime`.
    """
    if not is_datetime(value):
        raise TypeError(f"Expected datetime, got {type(value).__name__}")
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def validate_positive_snowflake(*, value: int, field_name: str) -> None:
    """Checks that a Discord snowflake ID is a whole number between 1 and PostgreSQL `BIGINT` max."""
    if not is_strict_int(value) or value <= 0 or value > MAX_BIGINT:
        raise ValueError(f"{field_name} must be a positive integer up to {MAX_BIGINT}")


def validate_positive_float(*, value: float, name: str) -> float:
    """Checks that `value` is a finite positive number (rejecting booleans) and returns it as `float`."""
    if not is_strict_number(value) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a positive finite number")
    return float(value)


def validate_non_negative_float(*, value: object, name: str) -> float:
    """Checks that `value` is a finite non-negative number (rejecting booleans and overflow)."""
    if not is_strict_number(value):
        raise ValueError(f"{name} must be a non-negative finite number")
    try:
        result = float(value)
    except OverflowError as err:
        raise ValueError(f"{name} must be a non-negative finite number") from err
    if not math.isfinite(result) or result < 0:
        raise ValueError(f"{name} must be a non-negative finite number")
    return result


def build_field_error(
    *,
    error_type: StrEnum,
    message_template: LiteralString,
    context: dict[str, object] | None = None,
) -> PydanticCustomError:
    """Builds a `PydanticCustomError` from a structured error enum and literal message template."""
    # Pyright expects LiteralString for PydanticCustomError's error_type, while StrEnum.value is typed as str.
    return PydanticCustomError(cast(LiteralString, error_type.value), message_template, context)


class DataInputModel(BaseModel):
    """Strict, frozen Pydantic base model for validating data-layer inputs."""

    model_config = ConfigDict(
        strict=True,
        arbitrary_types_allowed=True,
        extra="forbid",
        frozen=True,
    )


class FromAttributesInputModel(DataInputModel):
    """Strict, frozen Pydantic base model accepting matching dataclass/ORM attributes."""

    model_config = ConfigDict(from_attributes=True)


def coerce_non_string_iterable(value: object, *, error_message: str) -> tuple[object, ...]:
    """Converts a non-string, non-mapping iterable into a tuple or raises `ValueError(error_message)`."""
    if isinstance(value, str | bytes | Mapping) or not isinstance(value, Iterable):
        raise ValueError(error_message)
    return tuple(value)


def _validate_plain_date(value: object) -> date:
    if isinstance(value, datetime) or not isinstance(value, date):
        raise ValueError("must be a date (not a datetime)")
    return value


def _coerce_snowflake(value: object) -> int:
    if isinstance(value, bool) or value is None:
        raise ValueError("snowflake must be a positive integer")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped and stripped.isascii() and stripped.isdigit():
            return int(stripped)
        raise ValueError(f"snowflake must be a positive integer, got {value!r}")
    raise ValueError(f"snowflake must be a positive integer, got {value!r}")


def _coerce_iterable_to_list(value: object) -> list[object]:
    return list(
        coerce_non_string_iterable(
            value,
            error_message="must be an iterable of snowflake IDs, not a single string, bytes, mapping, or non-iterable",
        )
    )


def _coerce_iterable_to_tuple(value: object) -> tuple[object, ...]:
    return coerce_non_string_iterable(
        value,
        error_message="must be an iterable of snowflake IDs, not a single string, bytes, mapping, or non-iterable",
    )


def _dedupe_preserve_order(items: list[int]) -> list[int]:
    return list(dict.fromkeys(items))


def _dedupe_preserve_order_tuple(items: tuple[int, ...]) -> tuple[int, ...]:
    return tuple(dict.fromkeys(items))


def _coerce_uuid(value: object) -> UUID:
    if isinstance(value, UUID):
        return value
    if not isinstance(value, str):
        raise ValueError("must be a valid UUID or UUID string")
    stripped = value.strip()
    try:
        return UUID(stripped)
    except ValueError as err:
        raise ValueError(f"must be a valid UUID, got {value!r}") from err


def _coerce_source_id(value: object) -> str:
    if isinstance(value, bool) or value is None:
        raise ValueError("source_id must be a positive integer or non-empty string")
    if isinstance(value, int):
        if value <= 0 or value > MAX_BIGINT:
            raise ValueError(f"source_id must be between 1 and {MAX_BIGINT}")
        return str(value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError("source_id must be a non-empty string")
        return stripped
    raise ValueError("source_id must be a positive integer or non-empty string")


def _coerce_utc_datetime(value: object) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError("must be a datetime")
    return ensure_utc_datetime(value)


def unset_aware_before_validator[T](func: Callable[[object], T]) -> BeforeValidator:
    """Wraps a `BeforeValidator` callable so `UNSET` passes through unchanged without union error noise."""

    def _validate(value: object) -> T | UnsetType:
        # Return UNSET directly so partial-update models do not emit extra union-branch errors.
        if isinstance(value, UnsetType):
            return value
        return func(value)

    return BeforeValidator(_validate)


def str_enum_validator[E: StrEnum](
    enum_cls: type[E],
    *,
    allowed: Iterable[E] | None = None,
    allow_unset: bool = False,
) -> BeforeValidator:
    """Builds a Pydantic `BeforeValidator` accepting an `enum_cls` member or case-insensitive string."""
    # Restrict validation and error messages to `allowed` when provided (e.g. terminal-only states).
    allowed_members = tuple(enum_cls) if allowed is None else tuple(dict.fromkeys(allowed))
    if not allowed_members:
        raise ValueError(f"allowed must contain at least one {enum_cls.__name__} member")
    allowed_set = frozenset(allowed_members)
    valid = ", ".join(member.value for member in allowed_members)

    def _validate(value: object) -> E | UnsetType:
        if allow_unset and isinstance(value, UnsetType):
            return value
        if isinstance(value, enum_cls):
            if value not in allowed_set:
                raise ValueError(f"Unsupported value {value.value!r}. Must be one of: {valid}")
            return value
        if isinstance(value, str):
            normalized = value.strip().lower()
            try:
                member = enum_cls(normalized)
            except ValueError as err:
                raise ValueError(f"Unsupported value {value!r}. Must be one of: {valid}") from err
            if member not in allowed_set:
                raise ValueError(f"Unsupported value {value!r}. Must be one of: {valid}")
            return member
        raise ValueError(f"Must be a string ({valid}), got {value!r}")

    return BeforeValidator(_validate)


def _validate_snowflake_value(value: object) -> int:
    parsed = _coerce_snowflake(value)
    if parsed < 1 or parsed > MAX_BIGINT:
        raise ValueError(f"snowflake must be between 1 and {MAX_BIGINT}")
    return parsed


def _validate_nullable_snowflake_value(value: object) -> int | None:
    if value is None:
        return None
    return _validate_snowflake_value(value)


def _validate_unique_snowflakes_value(value: object) -> list[int]:
    items = _coerce_iterable_to_list(value)
    validated = [_validate_snowflake_value(item) for item in items]
    return _dedupe_preserve_order(validated)


def _validate_unique_snowflake_tuple_value(value: object) -> tuple[int, ...]:
    items = _coerce_iterable_to_tuple(value)
    validated = tuple(_validate_snowflake_value(item) for item in items)
    return _dedupe_preserve_order_tuple(validated)


SnowflakeId = Annotated[int, BeforeValidator(_coerce_snowflake), Field(ge=1, le=MAX_BIGINT)]
UniqueSnowflakes = Annotated[
    list[SnowflakeId],
    BeforeValidator(_coerce_iterable_to_list),
    AfterValidator(_dedupe_preserve_order),
]
UniqueSnowflakeTuple = Annotated[
    tuple[SnowflakeId, ...],
    BeforeValidator(_coerce_iterable_to_tuple),
    AfterValidator(_dedupe_preserve_order_tuple),
]
UnsetOrSnowflakeId = Annotated[int | UnsetType, unset_aware_before_validator(_validate_snowflake_value)]
UnsetOrNullableSnowflakeId = Annotated[
    int | UnsetType | None,
    unset_aware_before_validator(_validate_nullable_snowflake_value),
]
UnsetOrUniqueSnowflakes = Annotated[
    list[int] | UnsetType,
    unset_aware_before_validator(_validate_unique_snowflakes_value),
]
UnsetOrUniqueSnowflakeTuple = Annotated[
    tuple[int, ...] | UnsetType,
    unset_aware_before_validator(_validate_unique_snowflake_tuple_value),
]
NormalizedUUID = Annotated[UUID, BeforeValidator(_coerce_uuid)]
NonEmptyStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
SourceId = Annotated[str, BeforeValidator(_coerce_source_id)]
BigInt = Annotated[int, Field(ge=MIN_BIGINT, le=MAX_BIGINT)]
NonNegativeBigInt = Annotated[int, Field(ge=0, le=MAX_BIGINT)]
PositiveBigInt = Annotated[int, Field(ge=1, le=MAX_BIGINT)]
PositiveTimedelta = Annotated[timedelta, Field(gt=timedelta(0))]
PlainDate = Annotated[date, BeforeValidator(_validate_plain_date)]
UtcDatetime = Annotated[datetime, BeforeValidator(_coerce_utc_datetime)]


class CurrTimeInput(DataInputModel):
    """Validated input parameters for operations requiring only a UTC `curr_time`."""

    curr_time: UtcDatetime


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


def normalize_multiline(*, text: str) -> str | None:
    """Strips unsafe characters and outer whitespace while keeping internal line breaks, returning `None` if blank."""
    cleaned = strip_unsafe_chars(text=text).replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned or not _has_visible_chars(text=cleaned):
        return None
    return cleaned


def normalize_nfc_name(*, name: str) -> str | None:
    """Strips unsafe chars, collapses whitespace, and NFC-normalizes a name."""
    normalized = normalize_single_line(text=name)
    if normalized is None:
        return None
    return unicodedata.normalize("NFC", normalized)


def normalize_nfc_name_key(*, name: str) -> str:
    """Computes the case-insensitive NFC-normalized lookup key for a name."""
    return unicodedata.normalize("NFC", name.casefold())


_UNSAFE_URL_CATEGORIES: Final[frozenset[str]] = frozenset({"Cc", "Cf", "Cs"})


def normalize_http_url(*, url: str, max_length: int) -> str | None:
    """Validates and strips an `http(s)` URL within length limits, returning `None` if invalid."""
    stripped = url.strip()
    if not stripped or len(stripped) > max_length or not stripped.startswith(("https://", "http://")):
        return None
    if any(ch.isspace() or unicodedata.category(ch) in _UNSAFE_URL_CATEGORIES for ch in stripped):
        return None
    return stripped


def _coerce_emoji(value: object) -> str:
    normalized = normalize_emoji(value)
    if normalized.isascii() and normalized.isdigit():
        parsed = int(normalized)
        if parsed <= 0 or parsed > MAX_BIGINT:
            raise ValueError(f"emoji ID must be between 1 and {MAX_BIGINT}")
        return str(parsed)
    return normalized


NormalizedEmoji = Annotated[str, BeforeValidator(_coerce_emoji)]
