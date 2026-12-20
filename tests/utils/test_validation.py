from datetime import UTC, date, datetime, time, timedelta
from enum import Enum, StrEnum

import pytest

from utils.validation import (
    is_datetime,
    is_enum_member,
    is_plain_date,
    is_strict_int,
    is_strict_int_or_str,
    is_strict_number,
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
