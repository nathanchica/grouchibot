from datetime import UTC, date, datetime, time, timedelta, timezone
from enum import Enum, StrEnum
from typing import Any

import pytest

from utils.constants import MAX_BIGINT
from utils.validation import (
    ensure_utc_datetime,
    is_datetime,
    is_enum_member,
    is_plain_date,
    is_strict_int,
    is_strict_int_or_str,
    is_strict_number,
    require_non_negative_float,
    require_non_negative_int,
    require_plain_date,
    require_positive_float,
    require_positive_int,
    require_positive_snowflake,
    require_strict_int,
)


class _SampleStrEnum(StrEnum):
    ALPHA = "alpha"
    BETA = "beta"


class _OtherEnum(Enum):
    ONE = 1


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, True),
        (1, True),
        (-42, True),
        (True, False),
        (False, False),
        (0.0, False),
        (1.5, False),
        (float("nan"), False),
        (float("inf"), False),
        (-float("inf"), False),
        ("1", False),
        ("", False),
        (None, False),
        (datetime(2026, 1, 1, tzinfo=UTC), False),
        (date(2026, 1, 1), False),
        (time(12, 0), False),
        (timedelta(seconds=5), False),
    ],
)
def test_is_strict_int(value: object, expected: bool) -> None:
    assert is_strict_int(value) is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, True),
        (1, True),
        (-42, True),
        (0.0, True),
        (1.5, True),
        (-3.14, True),
        (float("nan"), True),
        (float("inf"), True),
        (-float("inf"), True),
        (True, False),
        (False, False),
        ("1", False),
        ("1.5", False),
        (None, False),
        (datetime(2026, 1, 1, tzinfo=UTC), False),
        (date(2026, 1, 1), False),
        (time(12, 0), False),
        (timedelta(seconds=5), False),
    ],
)
def test_is_strict_number(value: object, expected: bool) -> None:
    assert is_strict_number(value) is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, True),
        (1, True),
        (-42, True),
        ("", True),
        ("abc", True),
        ("123", True),
        (True, False),
        (False, False),
        (0.0, False),
        (1.5, False),
        (float("nan"), False),
        (float("inf"), False),
        (None, False),
        (datetime(2026, 1, 1, tzinfo=UTC), False),
        (date(2026, 1, 1), False),
        (time(12, 0), False),
        (timedelta(seconds=5), False),
    ],
)
def test_is_strict_int_or_str(value: object, expected: bool) -> None:
    assert is_strict_int_or_str(value) is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (datetime(2026, 1, 1, 12, 0), True),
        (datetime(2026, 1, 1, 12, 0, tzinfo=UTC), True),
        (date(2026, 1, 1), False),
        (time(12, 0), False),
        (timedelta(seconds=5), False),
        (0, False),
        (1.5, False),
        (float("nan"), False),
        (float("inf"), False),
        (True, False),
        (False, False),
        ("2026-01-01T00:00:00Z", False),
        (None, False),
    ],
)
def test_is_datetime(value: object, expected: bool) -> None:
    assert is_datetime(value) is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (date(2026, 1, 1), True),
        (datetime(2026, 1, 1, 12, 0), False),
        (datetime(2026, 1, 1, 12, 0, tzinfo=UTC), False),
        (time(12, 0), False),
        (timedelta(days=1), False),
        ("2026-01-01", False),
        (0, False),
        (1.5, False),
        (True, False),
        (None, False),
    ],
)
def test_is_plain_date(value: object, expected: bool) -> None:
    assert is_plain_date(value) is expected


@pytest.mark.parametrize(
    ("value", "enum_type", "expected"),
    [
        (_SampleStrEnum.ALPHA, _SampleStrEnum, True),
        (_SampleStrEnum.BETA, _SampleStrEnum, True),
        ("alpha", _SampleStrEnum, False),
        ("beta", _SampleStrEnum, False),
        (_OtherEnum.ONE, _SampleStrEnum, False),
        (1, _SampleStrEnum, False),
        (None, _SampleStrEnum, False),
        (_OtherEnum.ONE, _OtherEnum, True),
        (1, _OtherEnum, False),
    ],
)
def test_is_enum_member(value: object, enum_type: type[Enum], expected: bool) -> None:
    assert is_enum_member(value, enum_type) is expected


@pytest.mark.parametrize("value", [-42, 0, 1, 999])
def test_require_strict_int_valid(value: int) -> None:
    assert require_strict_int(value=value, name="count") == value


@pytest.mark.parametrize("value", [True, False, 0.0, 1.5, "1", None])
def test_require_strict_int_invalid(value: object) -> None:
    with pytest.raises(ValueError, match="count must be an integer"):
        require_strict_int(value=value, name="count")  # type: ignore[arg-type]


@pytest.mark.parametrize("value", [1, 42])
def test_require_positive_int_valid(value: int) -> None:
    assert require_positive_int(value=value, name="limit") == value


@pytest.mark.parametrize("value", [0, -1, True, False, 1.5, "1", None])
def test_require_positive_int_invalid(value: object) -> None:
    with pytest.raises(ValueError, match="limit must be a positive integer"):
        require_positive_int(value=value, name="limit")  # type: ignore[arg-type]


@pytest.mark.parametrize("value", [0, 1, 42])
def test_require_non_negative_int_valid(value: int) -> None:
    assert require_non_negative_int(value=value, name="offset") == value


@pytest.mark.parametrize("value", [-1, True, False, 0.0, "0", None])
def test_require_non_negative_int_invalid(value: object) -> None:
    with pytest.raises(ValueError, match="offset must be a non-negative integer"):
        require_non_negative_int(value=value, name="offset")  # type: ignore[arg-type]


def test_require_positive_float_valid() -> None:
    result_int = require_positive_float(value=3, name="timeout")
    assert result_int == 3.0
    assert type(result_int) is float
    assert require_positive_float(value=0.25, name="timeout") == 0.25


@pytest.mark.parametrize(
    "value",
    [0, 0.0, -1, -0.5, float("nan"), float("inf"), -float("inf"), 10**400, True, False, "1.0", None],
)
def test_require_positive_float_invalid(value: object) -> None:
    with pytest.raises(ValueError, match="timeout must be a positive finite number"):
        require_positive_float(value=value, name="timeout")  # type: ignore[arg-type]


def test_require_non_negative_float_valid() -> None:
    result_zero = require_non_negative_float(value=0, name="score")
    assert result_zero == 0.0
    assert type(result_zero) is float
    assert require_non_negative_float(value=0.0, name="score") == 0.0
    assert require_non_negative_float(value=41.27, name="score") == 41.27


@pytest.mark.parametrize(
    "value",
    [-0.01, -1, float("nan"), float("inf"), -float("inf"), 10**400, True, False, "0.0", None],
)
def test_require_non_negative_float_invalid(value: object) -> None:
    with pytest.raises(ValueError, match="score must be a non-negative finite number"):
        require_non_negative_float(value=value, name="score")  # type: ignore[arg-type]


def test_require_plain_date_valid() -> None:
    sample = date(2026, 12, 31)
    assert require_plain_date(value=sample, name="target_date") == sample


@pytest.mark.parametrize(
    "value",
    [datetime(2026, 12, 31, 0, 0), datetime(2026, 12, 31, 0, 0, tzinfo=UTC), "2026-12-31", 1, True, None],
)
def test_require_plain_date_invalid(value: object) -> None:
    with pytest.raises(ValueError, match="target_date must be a date"):
        require_plain_date(value=value, name="target_date")  # type: ignore[arg-type]


def test_ensure_utc_datetime_normalizes_and_validates() -> None:
    naive = datetime(2026, 12, 19, 6, 30, 0)
    pst = datetime(2026, 12, 18, 22, 30, 0, tzinfo=timezone(timedelta(hours=-8)))
    ist = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    expected = datetime(2026, 12, 19, 6, 30, 0, tzinfo=UTC)

    for value in (naive, pst, ist, expected):
        normalized = ensure_utc_datetime(value)
        assert normalized == expected
        assert normalized.tzinfo is UTC

    bad_datetimes: tuple[Any, ...] = (
        date(2026, 12, 19),
        time(12, 0),
        timedelta(minutes=5),
        "2026-12-19T06:30:00Z",
        12345,
        None,
    )
    for bad in bad_datetimes:
        with pytest.raises(TypeError, match="Expected datetime"):
            ensure_utc_datetime(bad)


@pytest.mark.parametrize("value", [1, 123456789012345678, MAX_BIGINT])
def test_require_positive_snowflake_valid(value: int) -> None:
    assert require_positive_snowflake(value=value, name="user_id") == value


@pytest.mark.parametrize(
    "value",
    [0, -1, MAX_BIGINT + 1, True, False, 1.5, float("nan"), "123", None],
)
def test_require_positive_snowflake_invalid(value: object) -> None:
    with pytest.raises(ValueError, match=f"user_id must be a positive integer up to {MAX_BIGINT}"):
        require_positive_snowflake(value=value, name="user_id")  # type: ignore[arg-type]
