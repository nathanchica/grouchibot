from dataclasses import dataclass
from datetime import date, datetime

from data.availability.constants import (
    MINUTES_PER_DAY,
    AvailabilityClearScope,
    AvailabilityOverrideMode,
)


@dataclass(frozen=True, slots=True)
class WeeklyAvailabilityWindow:
    """Canonical local wall-clock recurring weekly availability window (`[start_minute, end_minute)`)."""

    day_of_week: int
    start_minute: int
    end_minute: int

    @property
    def duration_minutes(self) -> int:
        """Returns the window duration in minutes."""
        return self.end_minute - self.start_minute


@dataclass(frozen=True, slots=True)
class OverrideAvailabilityWindow:
    """Canonical local wall-clock special-date availability window anchored on `override_date`."""

    start_minute: int
    end_minute: int

    @property
    def duration_minutes(self) -> int:
        """Returns the window duration in minutes."""
        return self.end_minute - self.start_minute

    @property
    def spills_overnight(self) -> bool:
        """Returns True when the window extends past local midnight into `override_date + 1`."""
        return self.end_minute > MINUTES_PER_DAY


@dataclass(frozen=True, slots=True)
class AvailabilityOverride:
    """Persisted special-hours or blackout override for a single local calendar date."""

    override_date: date
    override_mode: AvailabilityOverrideMode
    windows: tuple[OverrideAvailabilityWindow, ...] = ()

    @property
    def is_day_off(self) -> bool:
        """Returns True when this override replaces the date with zero available windows."""
        return self.override_mode == AvailabilityOverrideMode.REPLACE and not self.windows


@dataclass(frozen=True, slots=True)
class UserAvailabilitySnapshot:
    """Complete global availability snapshot for a user across weekly windows and date overrides."""

    user_id: int
    created_at: datetime | None = None
    updated_at: datetime | None = None
    weekly_windows: tuple[WeeklyAvailabilityWindow, ...] = ()
    overrides: tuple[AvailabilityOverride, ...] = ()

    @property
    def has_weekly_windows(self) -> bool:
        """Returns True when the user has at least one recurring weekly window."""
        return bool(self.weekly_windows)

    @property
    def has_overrides(self) -> bool:
        """Returns True when the user has at least one date override."""
        return bool(self.overrides)

    @property
    def has_availability(self) -> bool:
        """Returns True when the user has either weekly windows or date overrides."""
        return bool(self.weekly_windows or self.overrides)

    @property
    def is_empty(self) -> bool:
        """Returns True when the user has no saved weekly windows or date overrides."""
        return not self.has_availability


@dataclass(frozen=True, slots=True)
class UserAvailabilityBatchEntry:
    """Batched availability + configured timezone snapshot for a single user."""

    user_id: int
    timezone: str | None
    availability: UserAvailabilitySnapshot


@dataclass(frozen=True, slots=True)
class ReplaceWeeklyAvailabilityResult:
    """Outcome of replacing a user's recurring weekly availability windows."""

    availability: UserAvailabilitySnapshot
    changed: bool
    profile_deleted: bool = False


@dataclass(frozen=True, slots=True)
class ReplaceAvailabilityOverridesResult:
    """Outcome of replacing a user's full set of special-date availability overrides."""

    availability: UserAvailabilitySnapshot
    changed: bool
    profile_deleted: bool = False


@dataclass(frozen=True, slots=True)
class UpsertAvailabilityOverridesResult:
    """Outcome of upserting one or more special-date availability overrides for a user."""

    availability: UserAvailabilitySnapshot
    affected_overrides: tuple[AvailabilityOverride, ...]
    changed: bool
    expired_pruned: int = 0


@dataclass(frozen=True, slots=True)
class UpdateAvailabilityOverrideModesResult:
    """Outcome of toggling or updating `override_mode` on existing special-date overrides."""

    availability: UserAvailabilitySnapshot
    updated_overrides: tuple[AvailabilityOverride, ...]
    missing_dates: tuple[date, ...] = ()
    changed: bool = False


@dataclass(frozen=True, slots=True)
class ClearUserAvailabilityResult:
    """Outcome of clearing weekly, special, or all saved availability for a user."""

    availability: UserAvailabilitySnapshot
    scope: AvailabilityClearScope
    weekly_windows_deleted: int
    overrides_deleted: int
    profile_deleted: bool

    @property
    def cleared_anything(self) -> bool:
        """Returns True when any persisted availability rows or profile were deleted."""
        return self.weekly_windows_deleted > 0 or self.overrides_deleted > 0 or self.profile_deleted


@dataclass(frozen=True, slots=True)
class DeleteExpiredAvailabilityOverridesResult:
    """Counts and user IDs affected by sweeping expired availability overrides."""

    overrides_deleted: int
    profiles_deleted: int
    affected_user_ids: tuple[int, ...] = ()
