from dataclasses import dataclass
from enum import IntEnum
from typing import Final

from data.availability.constants import (
    AVAILABILITY_SLOT_MINUTES as AVAILABILITY_SLOT_MINUTES,
)
from data.availability.constants import (
    DAYS_PER_WEEK as DAYS_PER_WEEK,
)
from data.availability.constants import (
    MINUTES_PER_DAY as MINUTES_PER_DAY,
)

NOON_MINUTE: Final[int] = MINUTES_PER_DAY // 2
WEEKDAY_ABBREVS: Final[tuple[str, ...]] = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MAX_SCHEDULE_INPUT_LENGTH: Final[int] = 1000
MAX_SCHEDULE_RULES: Final[int] = 50

MinuteRange = tuple[int, int]


class Weekday(IntEnum):
    """ISO-indexed weekday (`0 = Monday` through `6 = Sunday`)."""

    MON = 0
    TUE = 1
    WED = 2
    THU = 3
    FRI = 4
    SAT = 5
    SUN = 6


WEEKDAYS: Final[tuple[Weekday, ...]] = (Weekday.MON, Weekday.TUE, Weekday.WED, Weekday.THU, Weekday.FRI)
WEEKEND_DAYS: Final[tuple[Weekday, ...]] = (Weekday.SAT, Weekday.SUN)
ALL_WEEKDAYS: Final[tuple[Weekday, ...]] = tuple(Weekday)


def require_plain_int(*, value: object, name: str) -> int:
    """Validates that `value` is a non-boolean `int` and returns it."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    return value


def validate_weekday_index(*, day: object, name: str = "day_of_week") -> int:
    """Validates that `day` is a plain integer weekday index in `0..6`."""
    day_int = require_plain_int(value=day, name=name)
    if not (0 <= day_int < DAYS_PER_WEEK):
        raise ValueError(f"{name} must be in 0..{DAYS_PER_WEEK - 1}, got {day_int}")
    return day_int


def _validate_window_bounds(
    *,
    day_of_week: object,
    start_minute: object,
    end_minute: object,
) -> tuple[int, int, int]:
    day = validate_weekday_index(day=day_of_week, name="day_of_week")
    start = require_plain_int(value=start_minute, name="start_minute")
    end = require_plain_int(value=end_minute, name="end_minute")
    if not (0 <= start < MINUTES_PER_DAY):
        raise ValueError(f"start_minute must be in 0..{MINUTES_PER_DAY - 1}, got {start}")
    return day, start, end


@dataclass(frozen=True, slots=True)
class LocalAvailabilityWindow:
    """Canonical same-day local wall-clock availability window (`[start_minute, end_minute)`)."""

    day_of_week: int
    start_minute: int
    end_minute: int

    def __post_init__(self) -> None:
        _, start, end = _validate_window_bounds(
            day_of_week=self.day_of_week,
            start_minute=self.start_minute,
            end_minute=self.end_minute,
        )
        if not (start < end <= MINUTES_PER_DAY):
            raise ValueError(f"end_minute must satisfy {start} < end_minute <= {MINUTES_PER_DAY}, got {end}")
        if start % AVAILABILITY_SLOT_MINUTES != 0 or end % AVAILABILITY_SLOT_MINUTES != 0:
            raise ValueError(
                f"start_minute and end_minute must be multiples of {AVAILABILITY_SLOT_MINUTES}, got ({start}, {end})"
            )

    @property
    def duration_minutes(self) -> int:
        """Returns the window duration in minutes."""
        return self.end_minute - self.start_minute


@dataclass(frozen=True, slots=True)
class RawLocalWindow:
    """Pre-normalization local range allowing overnight wrap-around (`end_minute < start_minute`) or midnight end."""

    day_of_week: int
    start_minute: int
    end_minute: int

    def __post_init__(self) -> None:
        _, start, end = _validate_window_bounds(
            day_of_week=self.day_of_week,
            start_minute=self.start_minute,
            end_minute=self.end_minute,
        )
        if not (0 <= end <= MINUTES_PER_DAY):
            raise ValueError(f"end_minute must be in 0..{MINUTES_PER_DAY}, got {end}")
        if start % AVAILABILITY_SLOT_MINUTES != 0 or end % AVAILABILITY_SLOT_MINUTES != 0:
            raise ValueError(
                f"start_minute and end_minute must be multiples of {AVAILABILITY_SLOT_MINUTES}, got ({start}, {end})"
            )
        if start > 0 and start == end:
            raise ValueError(f"Non-midnight zero-length range ({start}, {end}) is invalid")


@dataclass(frozen=True, slots=True)
class GroupedDaySchedule:
    """Group of weekdays sharing an identical sequence of local availability intervals."""

    days: tuple[int, ...]
    ranges: tuple[MinuteRange, ...]
