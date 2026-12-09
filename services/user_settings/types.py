from dataclasses import dataclass

from data.user_settings.models import UserSettings
from utils.timezone import TimezoneInfo


@dataclass(frozen=True, slots=True)
class UserSettingsSnapshot:
    """User settings paired with resolved display metadata for active fields."""

    settings: UserSettings
    timezone_info: TimezoneInfo | None = None


@dataclass(frozen=True, slots=True)
class UpdateTimezoneResult:
    """Outcome of setting or clearing a user's configured timezone."""

    settings: UserSettings
    previous_timezone: str | None
    timezone_info: TimezoneInfo | None
    changed: bool
