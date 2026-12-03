from typing import Literal

from services.errors import ServiceError

TimeoutDurationReason = Literal[
    "missing",
    "missing_unit",
    "unparseable",
    "non_positive",
    "too_short",
    "too_long",
]


class TimeoutServiceError(ServiceError):
    """Base exception for expected timeout domain and validation rule rejections."""


class TimeoutQuoteError(TimeoutServiceError, ValueError):
    """Raised when quote formatting in timeout command arguments is invalid."""

    def __init__(self) -> None:
        super().__init__("Invalid quote formatting in command arguments")


class InvalidTimeoutDurationError(TimeoutServiceError, ValueError):
    """Raised when a timeout duration string is missing, malformed, or out of bounds."""

    def __init__(
        self,
        *,
        reason: TimeoutDurationReason,
        raw_value: str | None = None,
    ) -> None:
        self.reason = reason
        self.raw_value = raw_value
        super().__init__(f"Invalid timeout duration ({reason})")


class TimeoutMemberNotFoundError(TimeoutServiceError):
    """Raised when a guild member target cannot be resolved for a timeout command."""

    def __init__(self, *, token: str, has_duration: bool) -> None:
        self.token = token
        self.has_duration = has_duration
        super().__init__(f"Could not find server member {token!r}")


class BotTimeoutTargetError(TimeoutServiceError):
    """Raised when a moderator attempts to time out a bot or system account."""

    def __init__(self, *, is_system: bool = False) -> None:
        self.is_system = is_system
        super().__init__("Cannot time out a bot or system account")


class SelfTimeoutError(TimeoutServiceError):
    """Raised when a moderator attempts to time out themselves."""

    def __init__(self) -> None:
        super().__init__("Cannot time out yourself")


class MissingCancelTargetError(TimeoutServiceError):
    """Raised when `timeout cancel` is invoked without a target user."""

    def __init__(self) -> None:
        super().__init__("Missing target user for timeout cancel")


class TimeoutUserNotFoundError(TimeoutServiceError):
    """Raised when a user cannot be resolved for `timeout cancel`."""

    def __init__(self) -> None:
        super().__init__("Could not resolve user for timeout cancel")


class SelfTimeoutCancelError(TimeoutServiceError):
    """Raised when an admin attempts to cancel their own active timeout."""

    def __init__(self) -> None:
        super().__init__("Cannot cancel own timeout")


class TimeoutUsageError(TimeoutServiceError):
    """Raised when a timeout subcommand receives unexpected trailing arguments."""

    def __init__(self, *, subcommand: Literal["cancel", "list"]) -> None:
        self.subcommand = subcommand
        super().__init__(f"Invalid usage for timeout {subcommand}")
