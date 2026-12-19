"""UTC 30-minute block grid alignment helpers for rotation v2."""

from datetime import datetime, timedelta
from typing import Final

from data.common.validators import ensure_utc_datetime
from data.rotation_v2.constants import BLOCK_DURATION_MINUTES

BLOCK_STEP: Final[timedelta] = timedelta(minutes=BLOCK_DURATION_MINUTES)


def floor_30m(*, ts: datetime) -> datetime:
    """Rounds a UTC timestamp down to the start of its containing `:00` or `:30` block."""
    utc = ensure_utc_datetime(ts)
    floored_minute = 0 if utc.minute < BLOCK_DURATION_MINUTES else BLOCK_DURATION_MINUTES
    return utc.replace(minute=floored_minute, second=0, microsecond=0)


def ceil_30m(*, ts: datetime) -> datetime:
    """Rounds a UTC timestamp up to the next `:00` or `:30` boundary unless already aligned."""
    utc = ensure_utc_datetime(ts)
    floored = floor_30m(ts=utc)
    if floored == utc:
        return utc
    return floored + BLOCK_STEP


def is_on_30m_grid(*, ts: datetime) -> bool:
    """Returns True when `ts` falls exactly on a UTC `:00` or `:30` boundary."""
    utc = ensure_utc_datetime(ts)
    return floor_30m(ts=utc) == utc


def require_30m_grid(*, value: datetime, field_name: str) -> datetime:
    """Normalizes `value` to UTC and verifies exact `:00` or `:30` boundary alignment."""
    utc = ensure_utc_datetime(value)
    if not is_on_30m_grid(ts=utc):
        raise ValueError(f"{field_name} must align to a UTC :00 or :30 boundary")
    return utc
