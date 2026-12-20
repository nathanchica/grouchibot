from datetime import timedelta

import pytest

from services.timeout.errors import TimeoutErrorCode, TimeoutServiceError
from services.timeout.parser import (
    MAX_TIMEOUT_SECONDS,
    MIN_TIMEOUT_SECONDS,
    parse_timeout_duration,
    split_first_token,
)
from utils.duration import DurationErrorCode, DurationErrorContext


def test_split_first_token():
    assert split_first_token(raw_text="") == ("", "")
    assert split_first_token(raw_text="   \t\n ") == ("", "")
    assert split_first_token(raw_text="lsit") == ("lsit", "")
    assert split_first_token(raw_text="<@12345>   15mins ") == ("<@12345>", "15mins")
    assert split_first_token(raw_text='"Jake Smith" 1h 30m') == ("Jake Smith", "1h 30m")

    with pytest.raises(TimeoutServiceError) as quote_exc:
        split_first_token(raw_text='"unclosed quote 15m')
    assert quote_exc.value.code is TimeoutErrorCode.INVALID_QUOTES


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
    ("raw_duration", "expected_code", "expected_raw_value"),
    [
        (None, DurationErrorCode.MISSING, None),
        ("", DurationErrorCode.MISSING, None),
        ("   ", DurationErrorCode.MISSING, None),
        ("59s", DurationErrorCode.TOO_SHORT, None),
        ("59.6s", DurationErrorCode.TOO_SHORT, None),
        ("30 seconds", DurationErrorCode.TOO_SHORT, None),
        ("0.5 mins", DurationErrorCode.TOO_SHORT, None),
        ("0s", DurationErrorCode.NON_POSITIVE, None),
        ("-5m", DurationErrorCode.NON_POSITIVE, None),
        ("-3 days", DurationErrorCode.NON_POSITIVE, None),
        ("5 years 1 second", DurationErrorCode.TOO_LONG, None),
        ("6 years", DurationErrorCode.TOO_LONG, None),
        ("1826 days", DurationErrorCode.TOO_LONG, None),
        ("100000 years", DurationErrorCode.TOO_LONG, None),
        ("not a duration", DurationErrorCode.UNPARSEABLE, "not a duration"),
        ("tomorrow", DurationErrorCode.UNPARSEABLE, "tomorrow"),
        ("inf", DurationErrorCode.UNPARSEABLE, "inf"),
        ("infinity", DurationErrorCode.UNPARSEABLE, "infinity"),
        ("nan", DurationErrorCode.UNPARSEABLE, "nan"),
        ("1e50y", DurationErrorCode.UNPARSEABLE, "1e50y"),
        ("15", DurationErrorCode.MISSING_UNIT, "15"),
        ("+90", DurationErrorCode.MISSING_UNIT, "+90"),
        ("-90", DurationErrorCode.MISSING_UNIT, "-90"),
        ("- 90", DurationErrorCode.MISSING_UNIT, "- 90"),
        ("90.5", DurationErrorCode.MISSING_UNIT, "90.5"),
        ("1e3", DurationErrorCode.MISSING_UNIT, "1e3"),
        ("1_000", DurationErrorCode.MISSING_UNIT, "1_000"),
        ("0", DurationErrorCode.MISSING_UNIT, "0"),
    ],
)
def test_parse_timeout_duration_rejects_invalid_and_out_of_bounds_inputs(
    raw_duration: str | None,
    expected_code: DurationErrorCode,
    expected_raw_value: str | None,
):
    with pytest.raises(TimeoutServiceError) as exc_info:
        parse_timeout_duration(raw_duration=raw_duration)

    assert exc_info.value.code is expected_code
    assert isinstance(exc_info.value.context, DurationErrorContext)
    assert exc_info.value.context.raw_value == expected_raw_value
