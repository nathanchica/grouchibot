from datetime import timedelta

import pytest

from services.errors import ServiceError
from services.timeout.errors import (
    InvalidTimeoutDurationError,
    TimeoutDurationReason,
    TimeoutServiceError,
)
from services.timeout.parser import (
    MAX_TIMEOUT_SECONDS,
    MIN_TIMEOUT_SECONDS,
    parse_timeout_duration,
)
from views.timeout.formatting import format_timeout_error_message


@pytest.mark.parametrize(
    ("raw_duration", "expected"),
    [
        ("1m", timedelta(minutes=1)),
        ("1 minute", timedelta(minutes=1)),
        ("15mins", timedelta(minutes=15)),
        ("  15   mins  ", timedelta(minutes=15)),
        ("3 days", timedelta(days=3)),
        ("1h 30m", timedelta(hours=1, minutes=30)),
        ("2d4h", timedelta(days=2, hours=4)),
        ("1.5 hours", timedelta(hours=1, minutes=30)),
        ("1 hour, 30 minutes", timedelta(hours=1, minutes=30)),
        ("1:30", timedelta(minutes=1, seconds=30)),
        ("2 weeks", timedelta(weeks=2)),
        ("5 years", timedelta(days=5 * 365)),
    ],
)
def test_parse_timeout_duration_valid_inputs(raw_duration: str, expected: timedelta):
    assert MIN_TIMEOUT_SECONDS == 60
    assert MAX_TIMEOUT_SECONDS == 5 * 365 * 24 * 60 * 60
    assert parse_timeout_duration(raw_duration=raw_duration) == expected


@pytest.mark.parametrize(
    ("raw_duration", "expected_reason", "expected_message"),
    [
        (None, "missing", "Please specify a timeout duration"),
        ("", "missing", "Please specify a timeout duration"),
        ("   ", "missing", "Please specify a timeout duration"),
        ("59s", "too_short", "at least 1 minute"),
        ("59.6s", "too_short", "at least 1 minute"),
        ("30 seconds", "too_short", "at least 1 minute"),
        ("0.5 mins", "too_short", "at least 1 minute"),
        ("0s", "non_positive", "greater than zero"),
        ("-5m", "non_positive", "greater than zero"),
        ("-3 days", "non_positive", "greater than zero"),
        ("5 years 1 second", "too_long", "cannot exceed 5 years"),
        ("6 years", "too_long", "cannot exceed 5 years"),
        ("1826 days", "too_long", "cannot exceed 5 years"),
        ("100000 years", "too_long", "cannot exceed 5 years"),
        ("not a duration", "unparseable", "Could not understand duration"),
        ("tomorrow", "unparseable", "Could not understand duration"),
        ("inf", "unparseable", "Could not understand duration"),
        ("nan", "unparseable", "Could not understand duration"),
        ("1e50y", "unparseable", "Could not understand duration"),
        ("15", "missing_unit", "include a time unit"),
        ("90", "missing_unit", "include a time unit"),
        ("+90", "missing_unit", "include a time unit"),
        ("-90", "missing_unit", "include a time unit"),
        ("- 90", "missing_unit", "include a time unit"),
        ("90.5", "missing_unit", "include a time unit"),
        ("1e3", "missing_unit", "include a time unit"),
        ("1_000", "missing_unit", "include a time unit"),
        ("0", "missing_unit", "include a time unit"),
    ],
)
def test_parse_timeout_duration_rejects_invalid_and_out_of_bounds_inputs(
    raw_duration: str | None,
    expected_reason: TimeoutDurationReason,
    expected_message: str,
):
    with pytest.raises(InvalidTimeoutDurationError) as exc_info:
        parse_timeout_duration(raw_duration=raw_duration)
    assert isinstance(exc_info.value, ValueError)
    assert isinstance(exc_info.value, TimeoutServiceError)
    assert isinstance(exc_info.value, ServiceError)
    assert exc_info.value.reason == expected_reason
    assert expected_message in format_timeout_error_message(error=exc_info.value)


def test_parse_timeout_duration_escapes_mentions_and_backticks_in_formatted_preview():
    with pytest.raises(InvalidTimeoutDurationError) as exc_info:
        parse_timeout_duration(raw_duration="@everyone @here bad`input " + ("x" * 80))

    assert exc_info.value.reason == "unparseable"
    assert exc_info.value.raw_value is not None
    msg = format_timeout_error_message(error=exc_info.value)
    assert "@everyone" not in msg
    assert "@\u200beveryone" in msg
    assert "bad'input" in msg
    assert msg.count("`") == 6
    assert "..." in msg
