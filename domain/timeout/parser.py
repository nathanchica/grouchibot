"""Pure duration parsing for timeout commands."""

from datetime import timedelta

from domain.timeout.constants import MAX_TIMEOUT_SECONDS, MIN_TIMEOUT_SECONDS
from domain.timeout.errors import TimeoutDomainError
from utils.duration import InvalidDurationError, parse_duration


def parse_timeout_duration(*, raw_duration: str | None) -> timedelta:
    """Parses a natural-language duration string (e.g. '15mins', '3 days') into a validated timedelta."""
    try:
        return parse_duration(
            raw_duration=raw_duration,
            min_seconds=MIN_TIMEOUT_SECONDS,
            max_seconds=MAX_TIMEOUT_SECONDS,
        )
    except InvalidDurationError as err:
        raise TimeoutDomainError.duration(
            code=err.code,
            raw_value=err.context.raw_value,
            min_seconds=err.context.min_seconds,
            max_seconds=err.context.max_seconds,
        ) from err
