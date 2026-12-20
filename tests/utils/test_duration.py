from datetime import timedelta
from typing import Any

import pytest

from utils.duration import (
    DEFAULT_MAX_DURATION_SECONDS,
    DEFAULT_MIN_DURATION_SECONDS,
    DurationErrorCode,
    InvalidDurationError,
    is_unitless_number,
    parse_duration,
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("15", True),
        (" +90 ", True),
        ("-90", True),
        ("- 90", True),
        ("90.5", True),
        ("1e3", True),
        ("1_000", True),
        ("0", True),
        ("", False),
        ("   ", False),
        ("+", False),
        ("-", False),
        ("inf", False),
        ("INF", False),
        ("infinity", False),
        ("nan", False),
        ("15m", False),
        ("1:30", False),
    ],
)
def test_is_unitless_number(value: str, expected: bool):
    assert is_unitless_number(value=value) is expected


@pytest.mark.parametrize(
    ("raw_duration", "expected"),
    [
        ("1m", timedelta(minutes=1)),
        ("30m", timedelta(minutes=30)),
        ("60.4s", timedelta(seconds=60)),
        ("60.6s", timedelta(seconds=61)),
        ("  15   mins  ", timedelta(minutes=15)),
        ("1h 30m", timedelta(hours=1, minutes=30)),
        ("2d4h", timedelta(days=2, hours=4)),
        ("1:30", timedelta(minutes=1, seconds=30)),
        ("2 weeks", timedelta(weeks=2)),
        ("5 years", timedelta(days=5 * 365)),
    ],
)
def test_parse_duration_valid_default_bounds(raw_duration: str, expected: timedelta):
    assert DEFAULT_MIN_DURATION_SECONDS == 60
    assert DEFAULT_MAX_DURATION_SECONDS == 5 * 365 * 24 * 60 * 60
    assert parse_duration(raw_duration=raw_duration) == expected


def test_parse_duration_custom_and_unbounded_limits():
    assert parse_duration(raw_duration="10s", min_seconds=5, max_seconds=30) == timedelta(seconds=10)
    assert parse_duration(raw_duration="1s", min_seconds=None, max_seconds=None) == timedelta(seconds=1)
    assert parse_duration(raw_duration="10 years", min_seconds=1, max_seconds=None) == timedelta(days=10 * 365)

    with pytest.raises(InvalidDurationError) as short_exc:
        parse_duration(raw_duration="4s", min_seconds=5, max_seconds=30)
    assert short_exc.value.code is DurationErrorCode.TOO_SHORT
    assert short_exc.value.context.min_seconds == 5
    assert short_exc.value.context.max_seconds == 30

    with pytest.raises(InvalidDurationError) as long_exc:
        parse_duration(raw_duration="31s", min_seconds=5, max_seconds=30)
    assert long_exc.value.code is DurationErrorCode.TOO_LONG
    assert long_exc.value.context.min_seconds == 5
    assert long_exc.value.context.max_seconds == 30

    with pytest.raises(InvalidDurationError) as subsecond_exc:
        parse_duration(raw_duration="0.2s", min_seconds=None, max_seconds=None)
    assert subsecond_exc.value.code is DurationErrorCode.TOO_SHORT
    assert subsecond_exc.value.context.min_seconds == 1
    assert subsecond_exc.value.context.max_seconds is None


@pytest.mark.parametrize(
    ("raw_duration", "expected_code", "expected_raw_value"),
    [
        (None, DurationErrorCode.MISSING, None),
        ("", DurationErrorCode.MISSING, None),
        ("   ", DurationErrorCode.MISSING, None),
        ("59s", DurationErrorCode.TOO_SHORT, None),
        ("59.6s", DurationErrorCode.TOO_SHORT, None),
        ("0s", DurationErrorCode.NON_POSITIVE, None),
        ("-5m", DurationErrorCode.NON_POSITIVE, None),
        ("5 years 1 second", DurationErrorCode.TOO_LONG, None),
        ("not a duration", DurationErrorCode.UNPARSEABLE, "not a duration"),
        ("inf", DurationErrorCode.UNPARSEABLE, "inf"),
        ("nan", DurationErrorCode.UNPARSEABLE, "nan"),
        ("15", DurationErrorCode.MISSING_UNIT, "15"),
        ("0", DurationErrorCode.MISSING_UNIT, "0"),
    ],
)
def test_parse_duration_rejects_invalid_inputs(
    raw_duration: str | None,
    expected_code: DurationErrorCode,
    expected_raw_value: str | None,
):
    with pytest.raises(InvalidDurationError) as exc_info:
        parse_duration(raw_duration=raw_duration)

    assert exc_info.value.code is expected_code
    assert exc_info.value.context.raw_value == expected_raw_value


def test_parse_duration_validates_bound_arguments():
    bad_mins: tuple[Any, ...] = (0, -5, True, False, 1.5, float("nan"), float("inf"), "60")
    for bad_min in bad_mins:
        with pytest.raises(ValueError, match="min_seconds"):
            parse_duration(raw_duration="5m", min_seconds=bad_min)

    bad_maxes: tuple[Any, ...] = (0, -1, True, False, 1.5, float("nan"), float("inf"), "60")
    for bad_max in bad_maxes:
        with pytest.raises(ValueError, match="max_seconds"):
            parse_duration(raw_duration="5m", max_seconds=bad_max)

    with pytest.raises(ValueError, match="min_seconds cannot exceed max_seconds"):
        parse_duration(raw_duration="5m", min_seconds=120, max_seconds=60)
