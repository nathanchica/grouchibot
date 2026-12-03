from datetime import timedelta

import pytest

from services.timeout.errors import InvalidTimeoutDurationError, TimeoutDurationReason, TimeoutQuoteError
from services.timeout.parser import (
    MAX_TIMEOUT_SECONDS,
    MIN_TIMEOUT_SECONDS,
    parse_timeout_duration,
    split_first_token,
)


def test_split_first_token():
    assert split_first_token(raw_text="") == ("", "")
    assert split_first_token(raw_text="   \t\n ") == ("", "")
    assert split_first_token(raw_text="lsit") == ("lsit", "")
    assert split_first_token(raw_text="<@12345>   15mins ") == ("<@12345>", "15mins")
    assert split_first_token(raw_text='"Jake Smith" 1h 30m') == ("Jake Smith", "1h 30m")

    with pytest.raises(TimeoutQuoteError):
        split_first_token(raw_text='"unclosed quote 15m')


@pytest.mark.parametrize(
    ("raw_duration", "expected"),
    [
        ("1m", timedelta(minutes=1)),
        ("1 minute", timedelta(minutes=1)),
        ("60.4s", timedelta(seconds=60)),
        ("60.6s", timedelta(seconds=61)),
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
    ("raw_duration", "expected_reason", "expected_raw_value"),
    [
        (None, "missing", None),
        ("", "missing", None),
        ("   ", "missing", None),
        ("59s", "too_short", None),
        ("59.6s", "too_short", None),
        ("30 seconds", "too_short", None),
        ("0.5 mins", "too_short", None),
        ("0s", "non_positive", None),
        ("-5m", "non_positive", None),
        ("-3 days", "non_positive", None),
        ("5 years 1 second", "too_long", None),
        ("6 years", "too_long", None),
        ("1826 days", "too_long", None),
        ("100000 years", "too_long", None),
        ("not a duration", "unparseable", "not a duration"),
        ("tomorrow", "unparseable", "tomorrow"),
        ("inf", "unparseable", "inf"),
        ("infinity", "unparseable", "infinity"),
        ("nan", "unparseable", "nan"),
        ("1e50y", "unparseable", "1e50y"),
        ("15", "missing_unit", "15"),
        ("+90", "missing_unit", "+90"),
        ("-90", "missing_unit", "-90"),
        ("- 90", "missing_unit", "- 90"),
        ("90.5", "missing_unit", "90.5"),
        ("1e3", "missing_unit", "1e3"),
        ("1_000", "missing_unit", "1_000"),
        ("0", "missing_unit", "0"),
    ],
)
def test_parse_timeout_duration_rejects_invalid_and_out_of_bounds_inputs(
    raw_duration: str | None,
    expected_reason: TimeoutDurationReason,
    expected_raw_value: str | None,
):
    with pytest.raises(InvalidTimeoutDurationError) as exc_info:
        parse_timeout_duration(raw_duration=raw_duration)

    assert exc_info.value.reason == expected_reason
    assert exc_info.value.raw_value == expected_raw_value
