from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import IntEnum
from typing import Final, assert_never
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from data.availability.constants import (
    AVAILABILITY_OVERRIDE_MAX_HORIZON_DAYS as AVAILABILITY_OVERRIDE_MAX_HORIZON_DAYS,
)
from data.availability.constants import (
    AVAILABILITY_OVERRIDE_SWEEP_GRACE_DAYS as AVAILABILITY_OVERRIDE_SWEEP_GRACE_DAYS,
)
from data.availability.constants import (
    AVAILABILITY_SLOT_MINUTES as AVAILABILITY_SLOT_MINUTES,
)
from data.availability.constants import (
    DAYS_PER_WEEK as DAYS_PER_WEEK,
)
from data.availability.constants import (
    MAX_OVERRIDE_END_MINUTE as MAX_OVERRIDE_END_MINUTE,
)
from data.availability.constants import (
    MINUTES_PER_DAY as MINUTES_PER_DAY,
)
from data.availability.constants import (
    USER_MAX_AVAILABILITY_OVERRIDES as USER_MAX_AVAILABILITY_OVERRIDES,
)
from data.availability.constants import (
    AvailabilityClearScope as AvailabilityClearScope,
)
from data.availability.constants import (
    AvailabilityOverrideMode as AvailabilityOverrideMode,
)
from data.availability.types import (
    AvailabilityOverride as AvailabilityOverride,
)
from data.availability.types import (
    ClearUserAvailabilityResult as ClearUserAvailabilityResult,
)
from data.availability.types import (
    DeleteExpiredAvailabilityOverridesResult as DeleteExpiredAvailabilityOverridesResult,
)
from data.availability.types import (
    OverrideAvailabilityWindow as OverrideAvailabilityWindow,
)
from data.availability.types import (
    UserAvailabilitySnapshot as UserAvailabilitySnapshot,
)
from data.availability.types import (
    WeeklyAvailabilityWindow as WeeklyAvailabilityWindow,
)
from data.common.validators import ensure_utc_datetime
from utils.lock import KeyedAsyncLock
from utils.timezone import TimezoneInfo

NOON_MINUTE: Final[int] = MINUTES_PER_DAY // 2
SECONDS_PER_DAY: Final[int] = MINUTES_PER_DAY * 60
WEEKDAY_ABBREVS: Final[tuple[str, ...]] = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MONTH_ABBREVS: Final[tuple[str, ...]] = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)
MAX_SCHEDULE_INPUT_LENGTH: Final[int] = 1000
MAX_SCHEDULE_RULES: Final[int] = 50
MAX_SPECIAL_DATE_RANGE_DAYS: Final[int] = 31
MAX_FIND_WHEN_INPUT_LENGTH: Final[int] = 200
MIN_FIND_OFFSET_SECONDS: Final[int] = 60
MIN_SPONTANEOUS_DURATION_SECONDS: Final[int] = AVAILABILITY_SLOT_MINUTES * 60
MAX_SPONTANEOUS_DURATION_SECONDS: Final[int] = SECONDS_PER_DAY
DEFAULT_EFFECTIVE_VIEW_DAYS: Final[int] = 7
DEFAULT_AVAILABILITY_LOCKS: Final[KeyedAsyncLock[int]] = KeyedAsyncLock()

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


def coerce_zoneinfo(*, timezone: str | ZoneInfo) -> ZoneInfo:
    """Coerces an IANA timezone string or `ZoneInfo` instance into a validated `ZoneInfo`."""
    if isinstance(timezone, ZoneInfo):
        return timezone
    if isinstance(timezone, str) and timezone.strip():
        try:
            return ZoneInfo(timezone.strip())
        except ZoneInfoNotFoundError as err:
            raise ValueError(f"Unknown IANA timezone: {timezone!r}") from err
    raise ValueError("timezone must be a valid IANA timezone name or ZoneInfo")


def require_plain_int(*, value: object, name: str) -> int:
    """Validates that `value` is a non-boolean `int` and returns it."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    return value


def require_positive_int(*, value: object, name: str) -> int:
    """Validates that `value` is a non-boolean positive `int` (`> 0`) and returns it."""
    int_val = require_plain_int(value=value, name=name)
    if int_val <= 0:
        raise ValueError(f"{name} must be positive, got {int_val}")
    return int_val


def require_non_negative_int(*, value: object, name: str) -> int:
    """Validates that `value` is a non-boolean non-negative `int` (`>= 0`) and returns it."""
    int_val = require_plain_int(value=value, name=name)
    if int_val < 0:
        raise ValueError(f"{name} must be non-negative, got {int_val}")
    return int_val


def require_plain_date(*, value: object, name: str) -> date:
    """Validates that `value` is a `date` (not a `datetime`) and returns it."""
    if isinstance(value, datetime) or not isinstance(value, date):
        raise ValueError(f"{name} must be a date")
    return value


def _validate_slot_granularity(*, start: int, end: int) -> None:
    if start % AVAILABILITY_SLOT_MINUTES != 0 or end % AVAILABILITY_SLOT_MINUTES != 0:
        raise ValueError(
            f"start_minute and end_minute must be multiples of {AVAILABILITY_SLOT_MINUTES}, got ({start}, {end})"
        )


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
        _validate_slot_granularity(start=start, end=end)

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
        _validate_slot_granularity(start=start, end=end)
        if start > 0 and start == end:
            raise ValueError(f"Non-midnight zero-length range ({start}, {end}) is invalid")


@dataclass(frozen=True, slots=True)
class GroupedDaySchedule:
    """Group of weekdays sharing an identical sequence of local availability intervals."""

    days: tuple[int, ...]
    ranges: tuple[MinuteRange, ...]


def validate_override_window_bounds(*, start_minute: object, end_minute: object) -> tuple[int, int]:
    """Validates canonical override window bounds, 24h max duration, and 30-minute granularity."""
    start = require_plain_int(value=start_minute, name="start_minute")
    end = require_plain_int(value=end_minute, name="end_minute")
    if not (0 <= start < MINUTES_PER_DAY):
        raise ValueError(f"start_minute must be in 0..{MINUTES_PER_DAY - 1}, got {start}")
    if not (start < end <= MAX_OVERRIDE_END_MINUTE):
        raise ValueError(f"end_minute must satisfy {start} < end_minute <= {MAX_OVERRIDE_END_MINUTE}, got {end}")
    if end - start > MINUTES_PER_DAY:
        raise ValueError(f"override window duration cannot exceed {MINUTES_PER_DAY} minutes")
    _validate_slot_granularity(start=start, end=end)
    return start, end


@dataclass(frozen=True, slots=True)
class RawOverrideWindow:
    """Pre-normalization local range for a special-date override, allowing overnight wrap or midnight end."""

    start_minute: int
    end_minute: int

    def __post_init__(self) -> None:
        start = require_plain_int(value=self.start_minute, name="start_minute")
        end = require_plain_int(value=self.end_minute, name="end_minute")
        if not (0 <= start < MINUTES_PER_DAY):
            raise ValueError(f"start_minute must be in 0..{MINUTES_PER_DAY - 1}, got {start}")
        if not (0 <= end <= MAX_OVERRIDE_END_MINUTE):
            raise ValueError(f"end_minute must be in 0..{MAX_OVERRIDE_END_MINUTE}, got {end}")
        _validate_slot_granularity(start=start, end=end)
        if start > 0 and start == end:
            raise ValueError(f"Non-midnight zero-length range ({start}, {end}) is invalid")
        if end > MINUTES_PER_DAY and (end - start) > MINUTES_PER_DAY:
            raise ValueError(f"override window duration cannot exceed {MINUTES_PER_DAY} minutes")


@dataclass(frozen=True, slots=True)
class GroupedSpecialSchedule:
    """Contiguous range of calendar dates sharing an identical override mode and windows."""

    start_date: date
    end_date: date
    override_mode: AvailabilityOverrideMode
    windows: tuple[OverrideAvailabilityWindow, ...] = ()

    def __post_init__(self) -> None:
        start_date = require_plain_date(value=self.start_date, name="start_date")
        end_date = require_plain_date(value=self.end_date, name="end_date")
        if start_date > end_date:
            raise ValueError(f"start_date {start_date} cannot be after end_date {end_date}")
        if self.override_mode == AvailabilityOverrideMode.ADD and not self.windows:
            raise ValueError("ADD override must include at least one window")

    @property
    def is_day_off(self) -> bool:
        """Returns True when this grouped override marks dates as full days off."""
        return self.override_mode == AvailabilityOverrideMode.REPLACE and not self.windows


@dataclass(frozen=True, slots=True)
class UtcAvailabilityInterval:
    """Half-open projected UTC availability interval (`[start_utc, end_utc)`)."""

    start_utc: datetime
    end_utc: datetime

    def __post_init__(self) -> None:
        start = ensure_utc_datetime(self.start_utc)
        end = ensure_utc_datetime(self.end_utc)
        if start >= end:
            raise ValueError(f"start_utc ({start.isoformat()}) must be before end_utc ({end.isoformat()})")
        object.__setattr__(self, "start_utc", start)
        object.__setattr__(self, "end_utc", end)

    @property
    def duration(self) -> timedelta:
        """Returns the interval duration as a `timedelta`."""
        return self.end_utc - self.start_utc

    @property
    def duration_minutes(self) -> float:
        """Returns the interval duration in minutes."""
        return (self.end_utc - self.start_utc).total_seconds() / 60.0


@dataclass(frozen=True, slots=True)
class ProjectedUsersAvailability:
    """Batched DST-safe UTC availability projection across multiple users."""

    window_start_utc: datetime
    window_end_utc: datetime
    intervals_by_user: dict[int, tuple[UtcAvailabilityInterval, ...]]
    updated_at_by_user: dict[int, datetime]
    missing_timezone_user_ids: frozenset[int]
    no_availability_user_ids: frozenset[int]


@dataclass(frozen=True, slots=True)
class ProjectedDisplayWindow:
    """Display-timezone minute window (`[start_minute, end_minute)`) allowing non-30m TZ offsets."""

    start_minute: int
    end_minute: int

    def __post_init__(self) -> None:
        start = require_plain_int(value=self.start_minute, name="start_minute")
        end = require_plain_int(value=self.end_minute, name="end_minute")
        if not (0 <= start < end <= MINUTES_PER_DAY):
            raise ValueError(f"Expected 0 <= start_minute < end_minute <= {MINUTES_PER_DAY}, got ({start}, {end})")

    @property
    def duration_minutes(self) -> int:
        """Returns the display window duration in minutes."""
        return self.end_minute - self.start_minute


@dataclass(frozen=True, slots=True)
class ProjectedDisplayDay:
    """Effective availability windows for a single calendar date in a display timezone."""

    display_date: date
    windows: tuple[ProjectedDisplayWindow, ...] = ()
    is_special: bool = False

    def __post_init__(self) -> None:
        require_plain_date(value=self.display_date, name="display_date")

    @property
    def is_all_day(self) -> bool:
        """Returns True when the day is covered from `0` to `MINUTES_PER_DAY` without gaps."""
        return self.windows == (ProjectedDisplayWindow(start_minute=0, end_minute=MINUTES_PER_DAY),)

    @property
    def is_empty(self) -> bool:
        """Returns True when the day has zero available windows."""
        return not self.windows


@dataclass(frozen=True, slots=True)
class SpecialOverrideDateFeedback:
    """Effective local hours and redundant-ADD detection for a saved special-date override."""

    override: AvailabilityOverride
    effective_ranges: tuple[MinuteRange, ...]
    already_covered_by_weekly: bool


@dataclass(frozen=True, slots=True)
class UserAvailabilityState:
    """Owner's canonical availability state with timezone metadata and lazily filtered active overrides."""

    user_id: int
    timezone_info: TimezoneInfo | None
    snapshot: UserAvailabilitySnapshot
    weekly_windows: tuple[LocalAvailabilityWindow, ...]
    active_overrides: tuple[AvailabilityOverride, ...]
    total_weekly_minutes: int

    @property
    def has_timezone(self) -> bool:
        """Returns True when the user has a configured timezone."""
        return self.timezone_info is not None

    @property
    def has_weekly_windows(self) -> bool:
        """Returns True when the user has at least one recurring weekly window."""
        return bool(self.weekly_windows)

    @property
    def has_active_overrides(self) -> bool:
        """Returns True when the user has at least one active special-date override."""
        return bool(self.active_overrides)

    @property
    def has_availability(self) -> bool:
        """Returns True when the user has either weekly windows or active overrides."""
        return bool(self.weekly_windows or self.active_overrides)

    def has_active_for_scope(self, *, scope: AvailabilityClearScope) -> bool:
        """Returns True when the user has active availability data within `scope`."""
        match scope:
            case AvailabilityClearScope.ALL:
                return self.has_availability
            case AvailabilityClearScope.WEEKLY:
                return self.has_weekly_windows
            case AvailabilityClearScope.SPECIAL:
                return self.has_active_overrides
            case _:
                assert_never(scope)

    def has_persisted_for_scope(self, *, scope: AvailabilityClearScope) -> bool:
        """Returns True when the underlying snapshot holds persisted rows within `scope`."""
        match scope:
            case AvailabilityClearScope.ALL:
                return self.snapshot.has_availability
            case AvailabilityClearScope.WEEKLY:
                return self.snapshot.has_weekly_windows
            case AvailabilityClearScope.SPECIAL:
                return self.snapshot.has_overrides
            case _:
                assert_never(scope)


@dataclass(frozen=True, slots=True)
class EffectiveAvailabilityView:
    """Privacy-safe projected availability view for a target user in a viewer or UTC timezone."""

    target_user_id: int
    is_self: bool
    target_has_timezone: bool
    target_has_availability: bool
    updated_at: datetime | None
    display_timezone: TimezoneInfo
    viewer_has_timezone: bool
    effective_days: tuple[ProjectedDisplayDay, ...]
    further_special_days: tuple[ProjectedDisplayDay, ...] = ()
    forced_utc: bool = False


@dataclass(frozen=True, slots=True)
class PreparedWeeklyAvailability:
    """Validated recurring weekly availability waiting for user confirmation before saving."""

    timezone_info: TimezoneInfo
    weekly_windows: tuple[LocalAvailabilityWindow, ...]
    total_weekly_minutes: int


@dataclass(frozen=True, slots=True)
class PreparedSpecialAvailability:
    """Validated special-date overrides waiting for user confirmation before saving."""

    timezone_info: TimezoneInfo
    overrides: tuple[AvailabilityOverride, ...]


PreparedAvailabilityEdit = PreparedWeeklyAvailability | PreparedSpecialAvailability


@dataclass(frozen=True, slots=True)
class SaveAvailabilityResult:
    """Outcome of replacing a user's recurring weekly or special-date availability."""

    availability: UserAvailabilitySnapshot
    timezone_info: TimezoneInfo
    weekly_windows: tuple[LocalAvailabilityWindow, ...]
    active_overrides: tuple[AvailabilityOverride, ...]
    total_weekly_minutes: int
    changed: bool
    profile_deleted: bool = False


class _SpecialOverrideFeedbackMixin:
    """Shared toggle-mode and redundant-ADD inspection properties for special-override mutation results."""

    __slots__ = ()
    date_feedback: tuple[SpecialOverrideDateFeedback, ...]

    @property
    def _feedback_overrides(self) -> tuple[AvailabilityOverride, ...]:
        raise NotImplementedError

    @property
    def toggleable_overrides(self) -> tuple[AvailabilityOverride, ...]:
        """Returns non-day-off overrides eligible to toggle between ADD and REPLACE."""
        return tuple(override for override in self._feedback_overrides if not override.is_day_off)

    @property
    def suggested_toggle_mode(self) -> AvailabilityOverrideMode | None:
        """Returns the opposite mode if all toggleable overrides share a single mode, else `None`."""
        toggleable = self.toggleable_overrides
        if not toggleable:
            return None
        modes = {override.override_mode for override in toggleable}
        if len(modes) != 1:
            return None
        current_mode = next(iter(modes))
        if current_mode == AvailabilityOverrideMode.ADD:
            return AvailabilityOverrideMode.REPLACE
        return AvailabilityOverrideMode.ADD

    @property
    def has_redundant_add(self) -> bool:
        """Returns True when any affected `ADD` override is already covered by recurring weekly hours."""
        return any(feedback.already_covered_by_weekly for feedback in self.date_feedback)


@dataclass(frozen=True, slots=True)
class UpsertSpecialAvailabilityResult(_SpecialOverrideFeedbackMixin):
    """Outcome of upserting one or more special-date overrides with effective feedback."""

    availability: UserAvailabilitySnapshot
    timezone_info: TimezoneInfo
    affected_overrides: tuple[AvailabilityOverride, ...]
    date_feedback: tuple[SpecialOverrideDateFeedback, ...]
    changed: bool
    expired_pruned: int = 0

    @property
    def _feedback_overrides(self) -> tuple[AvailabilityOverride, ...]:
        return self.affected_overrides


@dataclass(frozen=True, slots=True)
class UpdateSpecialOverrideModesResult(_SpecialOverrideFeedbackMixin):
    """Outcome of updating `override_mode` on existing special-date overrides."""

    availability: UserAvailabilitySnapshot
    timezone_info: TimezoneInfo
    updated_overrides: tuple[AvailabilityOverride, ...]
    date_feedback: tuple[SpecialOverrideDateFeedback, ...]
    missing_dates: tuple[date, ...] = ()
    changed: bool = False

    @property
    def _feedback_overrides(self) -> tuple[AvailabilityOverride, ...]:
        return self.updated_overrides


@dataclass(frozen=True, slots=True)
class ParsedFindTime:
    """Resolved UTC target timestamp for `/availability find`."""

    target_utc: datetime
    is_now: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "target_utc", ensure_utc_datetime(self.target_utc))
