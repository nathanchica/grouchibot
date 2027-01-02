"""Pure constants and enums for daily level-up announcements and configuration."""

from enum import StrEnum
from typing import Final

DEFAULT_DAILY_LEVELUP_MESSAGE: Final[str] = "Gz to our guildies who've leveled up"
DEFAULT_DAILY_LEVELUP_SHOW_STREAKS: Final[bool] = True
DAILY_LEVELUP_MESSAGE_MAX_LENGTH: Final[int] = 500
DAILY_LEVELUP_MAX_ALLOWED_ROLES: Final[int] = 25


class DailyLevelupFieldErrorType(StrEnum):
    """Structured `PydanticCustomError` error types for daily level-up configuration fields."""

    MESSAGE_TOO_LONG = "daily_levelup_message_too_long"


class DailyLevelupConfigStatus(StrEnum):
    """Activation state for a server's daily level-up announcement configuration."""

    ACTIVE = "active"
    MISSING_ROLES = "missing_roles"
    MISSING_CHANNEL = "missing_channel"
    DISABLED = "disabled"
