from dataclasses import dataclass

from data.user_settings.models import UserSettings
from utils.timezone import TimezoneInfo


@dataclass(frozen=True, slots=True)
class UserSettingsSnapshot:
    """User settings paired with resolved display metadata for active fields."""

    settings: UserSettings
    timezone_info: TimezoneInfo | None = None


@dataclass(frozen=True, slots=True)
class TimezoneClearImpact:
    """Impact summary before clearing a user's timezone (checking active and persisted availability)."""

    user_id: int
    current_timezone: str | None
    timezone_info: TimezoneInfo | None
    has_weekly_windows: bool = False
    has_active_overrides: bool = False
    has_any_availability_rows: bool = False

    @property
    def has_saved_availability(self) -> bool:
        """Returns True when the user has recurring weekly windows or active special overrides."""
        return self.has_weekly_windows or self.has_active_overrides


@dataclass(frozen=True, slots=True)
class UpdateTimezoneResult:
    """Outcome of setting or clearing a user's configured timezone.

    Attributes:
        has_saved_availability: True after setting a timezone when the user has recurring weekly
            windows or active special-date overrides.
        availability_cleared: True after clearing a timezone when any persisted availability rows
            (weekly windows or special-date overrides, including expired-only ones) were deleted
            by the cascade.
        active_availability_cleared: True after clearing a timezone when recurring weekly windows
            or active special-date overrides were deleted (matching
            `TimezoneClearImpact.has_saved_availability` for user-facing confirmation copy).
    """

    settings: UserSettings
    previous_timezone: str | None
    timezone_info: TimezoneInfo | None
    changed: bool
    has_saved_availability: bool = False
    availability_cleared: bool = False
    active_availability_cleared: bool = False
