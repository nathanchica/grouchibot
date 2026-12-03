from datetime import timedelta

import pytest

from services.errors import ServiceError
from services.timeout import (
    MAX_TIMEOUT_SECONDS,
    MIN_TIMEOUT_SECONDS,
    InvalidTimeoutDurationError,
    TimeoutServiceError,
    parse_timeout_duration,
)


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
    ("raw_duration", "expected_message"),
    [
        (None, "Please specify a timeout duration"),
        ("", "Please specify a timeout duration"),
        ("   ", "Please specify a timeout duration"),
        ("59s", "at least 1 minute"),
        ("59.6s", "at least 1 minute"),
        ("30 seconds", "at least 1 minute"),
        ("0.5 mins", "at least 1 minute"),
        ("0s", "greater than zero"),
        ("-5m", "greater than zero"),
        ("-3 days", "greater than zero"),
        ("5 years 1 second", "cannot exceed 5 years"),
        ("6 years", "cannot exceed 5 years"),
        ("1826 days", "cannot exceed 5 years"),
        ("100000 years", "cannot exceed 5 years"),
        ("not a duration", "Could not understand duration"),
        ("tomorrow", "Could not understand duration"),
        ("inf", "Could not understand duration"),
        ("nan", "Could not understand duration"),
        ("1e50y", "Could not understand duration"),
        ("15", "include a time unit"),
        ("90", "include a time unit"),
        ("+90", "include a time unit"),
        ("-90", "include a time unit"),
        ("- 90", "include a time unit"),
        ("90.5", "include a time unit"),
        ("1e3", "include a time unit"),
        ("1_000", "include a time unit"),
        ("0", "include a time unit"),
    ],
)
def test_parse_timeout_duration_rejects_invalid_and_out_of_bounds_inputs(
    raw_duration: str | None,
    expected_message: str,
):
    with pytest.raises(ValueError, match=expected_message) as exc_info:
        parse_timeout_duration(raw_duration=raw_duration)
    assert isinstance(exc_info.value, InvalidTimeoutDurationError)
    assert isinstance(exc_info.value, TimeoutServiceError)
    assert isinstance(exc_info.value, ServiceError)


def test_parse_timeout_duration_escapes_mentions_and_backticks_in_error_preview():
    with pytest.raises(ValueError) as exc_info:
        parse_timeout_duration(raw_duration="@everyone @here bad`input " + ("x" * 80))

    msg = str(exc_info.value)
    assert "@everyone" not in msg
    assert "@\u200beveryone" in msg
    assert "bad'input" in msg
    assert msg.count("`") == 6
    assert "..." in msg
