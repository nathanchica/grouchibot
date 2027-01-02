"""Pure constants for user timezone storage and validation."""

from typing import Final

USER_TIMEZONE_MAX_LENGTH: Final[int] = 64
USER_TIMEZONE_PATTERN: Final[str] = r"^[A-Za-z0-9_+/-]+$"
EXCLUDED_IANA_TIMEZONES: Final[frozenset[str]] = frozenset({"Factory", "localtime"})
