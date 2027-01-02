import math
from datetime import UTC, date, datetime
from enum import Enum
from typing import TypeGuard

from utils.constants import MAX_BIGINT


def _require_finite_number(*, value: object, name: str, requirement: str) -> float:
    # Reject non-numbers, booleans, non-finite floats, and ints too large for float conversion.
    if not is_strict_number(value):
        raise ValueError(f"{name} must be a {requirement} finite number")
    try:
        result = float(value)
    except OverflowError as err:
        raise ValueError(f"{name} must be a {requirement} finite number") from err
    if not math.isfinite(result):
        raise ValueError(f"{name} must be a {requirement} finite number")
    return result


def is_strict_int(value: object) -> TypeGuard[int]:
    """Returns True when `value` is a non-bool `int`."""
    return isinstance(value, int) and not isinstance(value, bool)


def is_strict_number(value: object) -> TypeGuard[int | float]:
    """Returns True when `value` is a non-bool `int` or `float`."""
    return isinstance(value, int | float) and not isinstance(value, bool)


def is_strict_int_or_str(value: object) -> TypeGuard[int | str]:
    """Returns True when `value` is a `str` or a non-bool `int`."""
    return isinstance(value, str) or is_strict_int(value)


def is_datetime(value: object) -> TypeGuard[datetime]:
    """Returns True when `value` is a `datetime` instance."""
    return isinstance(value, datetime)


def is_plain_date(value: object) -> TypeGuard[date]:
    """Returns True when `value` is a `date` (and not a `datetime`)."""
    return isinstance(value, date) and not isinstance(value, datetime)


def is_enum_member[E: Enum](value: object, enum_type: type[E]) -> TypeGuard[E]:
    """Returns True when `value` is an instance of `enum_type`."""
    return isinstance(value, enum_type)


def require_strict_int(*, value: int, name: str) -> int:
    """Validates that `value` is a non-bool `int` and returns it."""
    if not is_strict_int(value):
        raise ValueError(f"{name} must be an integer")
    return value


def require_positive_int(*, value: int, name: str) -> int:
    """Validates that `value` is a non-bool positive `int` (`> 0`) and returns it."""
    if not is_strict_int(value) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def require_non_negative_int(*, value: int, name: str) -> int:
    """Validates that `value` is a non-bool non-negative `int` (`>= 0`) and returns it."""
    if not is_strict_int(value) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def require_positive_float(*, value: float, name: str) -> float:
    """Validates that `value` is a finite positive non-bool number and returns it as `float`."""
    result = _require_finite_number(value=value, name=name, requirement="positive")
    if result <= 0:
        raise ValueError(f"{name} must be a positive finite number")
    return result


def require_non_negative_float(*, value: float, name: str) -> float:
    """Validates that `value` is a finite non-negative non-bool number and returns it as `float`."""
    result = _require_finite_number(value=value, name=name, requirement="non-negative")
    if result < 0:
        raise ValueError(f"{name} must be a non-negative finite number")
    return result


def require_plain_date(*, value: date, name: str) -> date:
    """Validates that `value` is a `date` (not a `datetime`) and returns it."""
    if not is_plain_date(value):
        raise ValueError(f"{name} must be a date")
    return value


def require_positive_snowflake(*, value: int, name: str) -> int:
    """Validates that a Discord snowflake ID is a whole number between 1 and PostgreSQL `BIGINT` max."""
    if not is_strict_int(value) or value <= 0 or value > MAX_BIGINT:
        raise ValueError(f"{name} must be a positive integer up to {MAX_BIGINT}")
    return value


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
