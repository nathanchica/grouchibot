"""Pure constants and subcommand types for member timeouts."""

from typing import Final, Literal

from utils.duration import DEFAULT_MAX_DURATION_SECONDS, DEFAULT_MIN_DURATION_SECONDS

MIN_TIMEOUT_SECONDS: Final[int] = DEFAULT_MIN_DURATION_SECONDS
MAX_TIMEOUT_SECONDS: Final[int] = DEFAULT_MAX_DURATION_SECONDS

TimeoutUsageSubcommand = Literal["cancel", "list"]
