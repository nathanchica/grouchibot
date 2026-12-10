from enum import StrEnum
from typing import Final

AVAILABILITY_SLOT_MINUTES: Final[int] = 30
MINUTES_PER_DAY: Final[int] = 1440
MAX_OVERRIDE_END_MINUTE: Final[int] = MINUTES_PER_DAY * 2
DAYS_PER_WEEK: Final[int] = 7

USER_MAX_AVAILABILITY_OVERRIDES: Final[int] = 60
AVAILABILITY_OVERRIDE_MAX_HORIZON_DAYS: Final[int] = 90
AVAILABILITY_OVERRIDE_SWEEP_GRACE_DAYS: Final[int] = 2


class AvailabilityOverrideMode(StrEnum):
    """Supported per-date override modes for special availability entries."""

    REPLACE = "replace"
    ADD = "add"


class AvailabilityClearScope(StrEnum):
    """Supported scopes when clearing a user's persisted availability data."""

    ALL = "all"
    WEEKLY = "weekly"
    SPECIAL = "special"
