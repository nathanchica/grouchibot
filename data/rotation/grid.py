from datetime import datetime, timedelta
from typing import Final

from data.common.validators import ensure_utc_datetime
from data.rotation.constants import SHIFT_STEP_MINUTES

SHIFT_STEP: Final[timedelta] = timedelta(minutes=SHIFT_STEP_MINUTES)
_HALF_STEP: Final[timedelta] = timedelta(minutes=SHIFT_STEP_MINUTES // 2)


def floor_30m(*, ts: datetime) -> datetime:
    """Rounds a UTC timestamp down to the nearest `:00` or `:30` boundary."""
    utc = ensure_utc_datetime(ts)
    floored_minute = 0 if utc.minute < SHIFT_STEP_MINUTES else SHIFT_STEP_MINUTES
    return utc.replace(minute=floored_minute, second=0, microsecond=0)


def is_on_30m_grid(*, ts: datetime) -> bool:
    """Returns True when `ts` falls exactly on a `:00` or `:30` UTC boundary."""
    utc = ensure_utc_datetime(ts)
    return floor_30m(ts=utc) == utc


def ceil_30m(*, ts: datetime) -> datetime:
    """Rounds a UTC timestamp up to the next `:00` or `:30` boundary unless already aligned."""
    utc = ensure_utc_datetime(ts)
    floored = floor_30m(ts=utc)
    if floored == utc:
        return utc
    return floored + SHIFT_STEP


def round_nearest_30m(*, ts: datetime) -> datetime:
    """Snaps a UTC timestamp to the nearest `:00` or `:30` boundary, rounding `:15`/`:45` ties up."""
    utc = ensure_utc_datetime(ts)
    floored = floor_30m(ts=utc)
    if utc - floored >= _HALF_STEP:
        return floored + SHIFT_STEP
    return floored
