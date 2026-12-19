"""Unit tests for UTC 30-minute block grid helpers in `data.rotation_v2.grid`."""

from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from data.rotation_v2.grid import BLOCK_STEP, ceil_30m, floor_30m, is_on_30m_grid, require_30m_grid


def _utc(
    year: int = 2026,
    month: int = 12,
    day: int = 19,
    hour: int = 6,
    minute: int = 0,
    second: int = 0,
    microsecond: int = 0,
) -> datetime:
    return datetime(year, month, day, hour, minute, second, microsecond, tzinfo=UTC)


def test_block_step_is_30_minutes():
    assert timedelta(minutes=30) == BLOCK_STEP


@pytest.mark.parametrize("minute", [0, 30])
def test_exact_boundaries_utc_and_naive(minute: int):
    utc_ts = _utc(hour=6, minute=minute)
    naive_ts = datetime(2026, 12, 19, 6, minute, 0)

    assert is_on_30m_grid(ts=utc_ts) is True
    assert is_on_30m_grid(ts=naive_ts) is True

    assert floor_30m(ts=utc_ts) == utc_ts
    assert floor_30m(ts=naive_ts) == utc_ts
    assert floor_30m(ts=naive_ts).tzinfo is UTC

    assert ceil_30m(ts=utc_ts) == utc_ts
    assert ceil_30m(ts=naive_ts) == utc_ts
    assert ceil_30m(ts=naive_ts).tzinfo is UTC

    assert require_30m_grid(value=utc_ts, field_name="block_start_utc") == utc_ts
    assert require_30m_grid(value=naive_ts, field_name="block_start_utc") == utc_ts
    assert require_30m_grid(value=naive_ts, field_name="block_start_utc").tzinfo is UTC


@pytest.mark.parametrize(
    ("ts", "expected_floor", "expected_ceil"),
    [
        (_utc(hour=6, minute=1), _utc(hour=6, minute=0), _utc(hour=6, minute=30)),
        (_utc(hour=6, minute=15), _utc(hour=6, minute=0), _utc(hour=6, minute=30)),
        (_utc(hour=6, minute=29, second=59, microsecond=999999), _utc(hour=6, minute=0), _utc(hour=6, minute=30)),
        (_utc(hour=6, minute=31), _utc(hour=6, minute=30), _utc(hour=7, minute=0)),
        (_utc(hour=6, minute=59, second=59, microsecond=999999), _utc(hour=6, minute=30), _utc(hour=7, minute=0)),
        # Midnight rollover across day boundary.
        (_utc(day=19, hour=23, minute=45), _utc(day=19, hour=23, minute=30), _utc(day=20, hour=0, minute=0)),
        (
            _utc(day=19, hour=23, minute=59, second=59, microsecond=999999),
            _utc(day=19, hour=23, minute=30),
            _utc(day=20, hour=0, minute=0),
        ),
        # Non-zero seconds or microseconds on :00/:30 are off-grid and round up.
        (_utc(hour=6, minute=0, second=1), _utc(hour=6, minute=0), _utc(hour=6, minute=30)),
        (_utc(hour=6, minute=0, microsecond=1), _utc(hour=6, minute=0), _utc(hour=6, minute=30)),
        (_utc(hour=6, minute=30, second=1), _utc(hour=6, minute=30), _utc(hour=7, minute=0)),
        (_utc(hour=6, minute=30, microsecond=1), _utc(hour=6, minute=30), _utc(hour=7, minute=0)),
    ],
)
def test_off_grid_timestamps_floor_ceil_and_reject(
    ts: datetime,
    expected_floor: datetime,
    expected_ceil: datetime,
):
    assert is_on_30m_grid(ts=ts) is False
    assert floor_30m(ts=ts) == expected_floor
    assert ceil_30m(ts=ts) == expected_ceil

    with pytest.raises(ValueError, match="gap_start_utc must align to a UTC :00 or :30 boundary"):
        require_30m_grid(value=ts, field_name="gap_start_utc")


@pytest.mark.parametrize(
    ("ts", "expected_on_grid", "expected_floor", "expected_ceil"),
    [
        # Negative whole-hour offset (-08:00): 22:30-08:00 == 06:30 UTC (on grid).
        (
            datetime(2026, 12, 18, 22, 30, 0, tzinfo=timezone(timedelta(hours=-8))),
            True,
            _utc(day=19, hour=6, minute=30),
            _utc(day=19, hour=6, minute=30),
        ),
        (
            datetime(2026, 12, 18, 22, 59, 0, tzinfo=timezone(timedelta(hours=-8))),
            False,
            _utc(day=19, hour=6, minute=30),
            _utc(day=19, hour=7, minute=0),
        ),
        # Positive whole-hour offset (+09:00): 15:00+09:00 == 06:00 UTC (on grid).
        (
            datetime(2026, 12, 19, 15, 0, 0, tzinfo=timezone(timedelta(hours=9))),
            True,
            _utc(day=19, hour=6, minute=0),
            _utc(day=19, hour=6, minute=0),
        ),
        (
            datetime(2026, 12, 19, 15, 12, 30, tzinfo=timezone(timedelta(hours=9))),
            False,
            _utc(day=19, hour=6, minute=0),
            _utc(day=19, hour=6, minute=30),
        ),
        # Half-hour offset (+05:30 IST): 12:00+05:30 == 06:30 UTC (on grid).
        (
            datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone(timedelta(hours=5, minutes=30))),
            True,
            _utc(day=19, hour=6, minute=30),
            _utc(day=19, hour=6, minute=30),
        ),
        (
            datetime(2026, 12, 19, 12, 15, 0, tzinfo=timezone(timedelta(hours=5, minutes=30))),
            False,
            _utc(day=19, hour=6, minute=30),
            _utc(day=19, hour=7, minute=0),
        ),
    ],
)
def test_non_utc_offsets_normalize_to_utc(
    ts: datetime,
    expected_on_grid: bool,
    expected_floor: datetime,
    expected_ceil: datetime,
):
    assert is_on_30m_grid(ts=ts) is expected_on_grid
    assert floor_30m(ts=ts) == expected_floor
    assert floor_30m(ts=ts).tzinfo is UTC
    assert ceil_30m(ts=ts) == expected_ceil
    assert ceil_30m(ts=ts).tzinfo is UTC

    if expected_on_grid:
        assert require_30m_grid(value=ts, field_name="horizon_end_utc") == expected_floor
    else:
        with pytest.raises(ValueError, match="horizon_end_utc must align to a UTC :00 or :30 boundary"):
            require_30m_grid(value=ts, field_name="horizon_end_utc")


@pytest.mark.parametrize("bad_input", [date(2026, 12, 19), "2026-12-19T06:00:00Z", None])
def test_grid_helpers_reject_non_datetime_inputs(bad_input: object):
    with pytest.raises(TypeError, match="Expected datetime"):
        floor_30m(ts=bad_input)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="Expected datetime"):
        ceil_30m(ts=bad_input)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="Expected datetime"):
        is_on_30m_grid(ts=bad_input)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="Expected datetime"):
        require_30m_grid(value=bad_input, field_name="block_start_utc")  # type: ignore[arg-type]
