import math
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Final

import pytimeparse2

from utils.validation import is_strict_int

DEFAULT_MIN_DURATION_SECONDS: Final[int] = 60
DEFAULT_MAX_DURATION_SECONDS: Final[int] = 5 * 365 * 24 * 60 * 60


class DurationErrorCode(StrEnum):
    """Reason codes for duration string validation failures."""

    MISSING = "missing"
    MISSING_UNIT = "missing_unit"
    UNPARSEABLE = "unparseable"
    NON_POSITIVE = "non_positive"
    TOO_SHORT = "too_short"
    TOO_LONG = "too_long"


@dataclass(frozen=True, slots=True)
class DurationErrorContext:
    """Structured metadata attached to duration validation errors."""

    raw_value: str | None = None
    min_seconds: int | None = None
    max_seconds: int | None = None


class InvalidDurationError(ValueError):
    """Raised when a duration string is missing, malformed, or outside allowed bounds."""

    code: DurationErrorCode
    context: DurationErrorContext

    def __init__(
        self,
        *,
        code: DurationErrorCode,
        raw_value: str | None = None,
        min_seconds: int | None = None,
        max_seconds: int | None = None,
    ) -> None:
        self.code = code
        self.context = DurationErrorContext(
            raw_value=raw_value,
            min_seconds=min_seconds,
            max_seconds=max_seconds,
        )
        super().__init__(str(code))


def _validate_bound(*, value: int | None, name: str) -> None:
    if value is None:
        return
    if not is_strict_int(value) or value <= 0:
        raise ValueError(f"{name} must be a positive integer or None")


def is_unitless_number(*, value: str) -> bool:
    """Returns True when `value` is a bare numeric literal lacking time units or clock colons."""
    normalized = value.strip()
    if normalized.startswith(("+", "-")):
        normalized = normalized[1:].lstrip()
    if not normalized or normalized.lower() in {"inf", "infinity", "nan"}:
        return False
    try:
        float(normalized)
    except ValueError:
        return False
    return True


def parse_duration(
    *,
    raw_duration: str | None,
    min_seconds: int | None = DEFAULT_MIN_DURATION_SECONDS,
    max_seconds: int | None = DEFAULT_MAX_DURATION_SECONDS,
) -> timedelta:
    """Parses a natural-language duration string (e.g. '15mins', '3 days') into a validated timedelta."""
    _validate_bound(value=min_seconds, name="min_seconds")
    _validate_bound(value=max_seconds, name="max_seconds")
    if min_seconds is not None and max_seconds is not None and min_seconds > max_seconds:
        raise ValueError("min_seconds cannot exceed max_seconds")

    if raw_duration is None or not raw_duration.strip():
        raise InvalidDurationError(
            code=DurationErrorCode.MISSING,
            min_seconds=min_seconds,
            max_seconds=max_seconds,
        )

    cleaned = " ".join(raw_duration.strip().split())
    if is_unitless_number(value=cleaned):
        raise InvalidDurationError(
            code=DurationErrorCode.MISSING_UNIT,
            raw_value=cleaned,
            min_seconds=min_seconds,
            max_seconds=max_seconds,
        )

    parsed = pytimeparse2.parse(cleaned)
    if parsed is None or isinstance(parsed, bool) or not isinstance(parsed, int | float) or not math.isfinite(parsed):
        raise InvalidDurationError(
            code=DurationErrorCode.UNPARSEABLE,
            raw_value=cleaned,
            min_seconds=min_seconds,
            max_seconds=max_seconds,
        )

    if parsed <= 0:
        raise InvalidDurationError(
            code=DurationErrorCode.NON_POSITIVE,
            min_seconds=min_seconds,
            max_seconds=max_seconds,
        )
    if min_seconds is not None and parsed < min_seconds:
        raise InvalidDurationError(
            code=DurationErrorCode.TOO_SHORT,
            min_seconds=min_seconds,
            max_seconds=max_seconds,
        )
    if max_seconds is not None and parsed > max_seconds:
        raise InvalidDurationError(
            code=DurationErrorCode.TOO_LONG,
            min_seconds=min_seconds,
            max_seconds=max_seconds,
        )

    rounded_seconds = round(parsed)
    if rounded_seconds <= 0:
        raise InvalidDurationError(
            code=DurationErrorCode.TOO_SHORT,
            min_seconds=1 if min_seconds is None else min_seconds,
            max_seconds=max_seconds,
        )

    return timedelta(seconds=rounded_seconds)
