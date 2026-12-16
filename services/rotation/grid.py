from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Final

import portion as P

from data.common.validators import ensure_utc_datetime
from data.rotation.constants import SHIFT_STEP_MINUTES

ROTATION_HORIZON_HOURS: Final[int] = 24
ROTATION_RECOMPUTE_LEAD_MINUTES: Final[int] = 15

SHIFT_STEP: Final[timedelta] = timedelta(minutes=SHIFT_STEP_MINUTES)
_HALF_STEP: Final[timedelta] = timedelta(minutes=SHIFT_STEP_MINUTES // 2)


def is_on_30m_grid(*, ts: datetime) -> bool:
    """Returns True when `ts` falls exactly on a `:00` or `:30` UTC boundary."""
    utc = ensure_utc_datetime(ts)
    return utc.minute in (0, 30) and utc.second == 0 and utc.microsecond == 0


def floor_30m(*, ts: datetime) -> datetime:
    """Rounds a timestamp down to the nearest `:00` or `:30` UTC boundary."""
    utc = ensure_utc_datetime(ts)
    floored_minute = 0 if utc.minute < SHIFT_STEP_MINUTES else SHIFT_STEP_MINUTES
    return utc.replace(minute=floored_minute, second=0, microsecond=0)


def ceil_30m(*, ts: datetime) -> datetime:
    """Rounds a timestamp up to the next `:00` or `:30` UTC boundary unless already aligned."""
    utc = ensure_utc_datetime(ts)
    floored = floor_30m(ts=utc)
    if floored == utc:
        return utc
    return floored + SHIFT_STEP


def round_nearest_30m(*, ts: datetime) -> datetime:
    """Snaps a timestamp to the nearest `:00` or `:30` UTC boundary, rounding `:15`/`:45` ties up."""
    utc = ensure_utc_datetime(ts)
    floored = floor_30m(ts=utc)
    if utc - floored >= _HALF_STEP:
        return floored + SHIFT_STEP
    return floored


def compute_horizon_end_utc(*, now_utc: datetime) -> datetime:
    """Computes the rolling 24-hour schedule horizon aligned up to the 30-minute UTC grid."""
    utc_now = ensure_utc_datetime(now_utc)
    return ceil_30m(ts=utc_now + timedelta(hours=ROTATION_HORIZON_HOURS))


def compute_default_recompute_start_utc(*, now_utc: datetime) -> datetime:
    """Computes the default unlocked recompute cutoff (`ceil_30m(now + 15m)`)."""
    utc_now = ensure_utc_datetime(now_utc)
    return ceil_30m(ts=utc_now + timedelta(minutes=ROTATION_RECOMPUTE_LEAD_MINUTES))


def build_schedule_blocks(
    *,
    start_utc: datetime,
    end_utc: datetime,
) -> tuple[tuple[datetime, datetime], ...]:
    """Splits `[start_utc, end_utc)` into chronological blocks aligned to `:00` / `:30` UTC."""
    start = ensure_utc_datetime(start_utc)
    end = ensure_utc_datetime(end_utc)
    if start >= end:
        return ()

    blocks: list[tuple[datetime, datetime]] = []
    cursor = start
    while cursor < end:
        # Advance to the next 30-minute boundary (or `end` if the final tail is shorter than 30m).
        next_boundary = floor_30m(ts=cursor) + SHIFT_STEP
        block_end = min(next_boundary, end)
        blocks.append((cursor, block_end))
        cursor = block_end
    return tuple(blocks)


def intervals_to_portion(*, intervals: Sequence[tuple[datetime, datetime]]) -> P.Interval:
    """Builds a coalesced `portion` interval union from half-open `(start_utc, end_utc)` pairs."""
    combined = P.empty()
    for raw_start, raw_end in intervals:
        start = ensure_utc_datetime(raw_start)
        end = ensure_utc_datetime(raw_end)
        if end > start:
            combined |= P.closedopen(start, end)
    return combined


def compute_open_gaps(
    *,
    window_start_utc: datetime,
    window_end_utc: datetime,
    occupied: Sequence[tuple[datetime, datetime]],
) -> tuple[tuple[datetime, datetime], ...]:
    """Returns sorted, coalesced unassigned `[start, end)` gaps within `[window_start_utc, window_end_utc)`."""
    start = ensure_utc_datetime(window_start_utc)
    end = ensure_utc_datetime(window_end_utc)
    if start >= end:
        return ()

    open_interval = P.closedopen(start, end) - intervals_to_portion(intervals=occupied)
    if open_interval.empty:
        return ()
    return tuple((atomic.lower, atomic.upper) for atomic in open_interval)
