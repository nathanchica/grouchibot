import math
from datetime import timedelta
from typing import Final, Literal

import pytimeparse2

DEFAULT_MIN_DURATION_SECONDS: Final[int] = 60
DEFAULT_MAX_DURATION_SECONDS: Final[int] = 5 * 365 * 24 * 60 * 60

DurationReason = Literal[
    "missing",
    "missing_unit",
    "unparseable",
    "non_positive",
    "too_short",
    "too_long",
]


class InvalidDurationError(ValueError):
    """Raised when a duration string is missing, malformed, or outside allowed bounds."""

    def __init__(
        self,
        *,
        reason: DurationReason,
        raw_value: str | None = None,
        min_seconds: int | None = None,
        max_seconds: int | None = None,
    ) -> None:
        self.reason = reason
        self.raw_value = raw_value
        self.min_seconds = min_seconds
        self.max_seconds = max_seconds
        super().__init__(f"Invalid duration ({reason})")


def _validate_bound(*, value: int | None, name: str) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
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
        raise InvalidDurationError(reason="missing", min_seconds=min_seconds, max_seconds=max_seconds)

    cleaned = " ".join(raw_duration.strip().split())
    if is_unitless_number(value=cleaned):
        raise InvalidDurationError(
            reason="missing_unit",
            raw_value=cleaned,
            min_seconds=min_seconds,
            max_seconds=max_seconds,
        )

    parsed = pytimeparse2.parse(cleaned)
    if parsed is None or isinstance(parsed, bool) or not isinstance(parsed, int | float) or not math.isfinite(parsed):
        raise InvalidDurationError(
            reason="unparseable",
            raw_value=cleaned,
            min_seconds=min_seconds,
            max_seconds=max_seconds,
        )

    if parsed <= 0:
        raise InvalidDurationError(reason="non_positive", min_seconds=min_seconds, max_seconds=max_seconds)
    if min_seconds is not None and parsed < min_seconds:
        raise InvalidDurationError(reason="too_short", min_seconds=min_seconds, max_seconds=max_seconds)
    if max_seconds is not None and parsed > max_seconds:
        raise InvalidDurationError(reason="too_long", min_seconds=min_seconds, max_seconds=max_seconds)

    rounded_seconds = round(parsed)
    if rounded_seconds <= 0:
        raise InvalidDurationError(reason="too_short", min_seconds=min_seconds, max_seconds=max_seconds)

    return timedelta(seconds=rounded_seconds)
