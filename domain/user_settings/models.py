"""Pure frozen DTOs for user settings workflows."""

from dataclasses import dataclass

from domain.timezone import TimezoneInfo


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
