from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Self

from services.errors import ServiceError
from utils.duration import (
    DEFAULT_MAX_DURATION_SECONDS,
    DEFAULT_MIN_DURATION_SECONDS,
    DurationErrorCode,
    DurationErrorContext,
)

TimeoutUsageSubcommand = Literal["cancel", "list"]


class TimeoutErrorCode(StrEnum):
    """Domain-specific error codes for the timeout feature."""

    INVALID_QUOTES = "timeout_invalid_quotes"
    MEMBER_NOT_FOUND = "timeout_member_not_found"
    BOT_TARGET = "timeout_bot_target"
    SELF_TIMEOUT = "timeout_self_timeout"
    MISSING_CANCEL_TARGET = "timeout_missing_cancel_target"
    USER_NOT_FOUND = "timeout_user_not_found"
    SELF_CANCEL = "timeout_self_cancel"
    INVALID_USAGE = "timeout_invalid_usage"


@dataclass(frozen=True, slots=True)
class TimeoutErrorContext:
    """Structured metadata attached to timeout domain errors."""

    token: str | None = None
    has_duration: bool = False
    is_system: bool = False
    subcommand: TimeoutUsageSubcommand | None = None


TimeoutCode = TimeoutErrorCode | DurationErrorCode
TimeoutContext = TimeoutErrorContext | DurationErrorContext


class TimeoutServiceError(ServiceError[TimeoutCode, TimeoutContext]):
    """Domain and validation exception for timeout commands."""

    @classmethod
    def invalid_quotes(cls) -> Self:
        return cls(code=TimeoutErrorCode.INVALID_QUOTES, context=TimeoutErrorContext())

    @classmethod
    def duration(
        cls,
        *,
        code: DurationErrorCode,
        raw_value: str | None = None,
        min_seconds: int | None = DEFAULT_MIN_DURATION_SECONDS,
        max_seconds: int | None = DEFAULT_MAX_DURATION_SECONDS,
    ) -> Self:
        return cls(
            code=code,
            context=DurationErrorContext(
                raw_value=raw_value,
                min_seconds=min_seconds,
                max_seconds=max_seconds,
            ),
        )

    @classmethod
    def member_not_found(cls, *, token: str, has_duration: bool) -> Self:
        return cls(
            code=TimeoutErrorCode.MEMBER_NOT_FOUND,
            context=TimeoutErrorContext(token=token, has_duration=has_duration),
        )

    @classmethod
    def bot_target(cls, *, is_system: bool = False) -> Self:
        return cls(
            code=TimeoutErrorCode.BOT_TARGET,
            context=TimeoutErrorContext(is_system=is_system),
        )

    @classmethod
    def self_timeout(cls) -> Self:
        return cls(code=TimeoutErrorCode.SELF_TIMEOUT, context=TimeoutErrorContext())

    @classmethod
    def missing_cancel_target(cls) -> Self:
        return cls(code=TimeoutErrorCode.MISSING_CANCEL_TARGET, context=TimeoutErrorContext())

    @classmethod
    def user_not_found(cls) -> Self:
        return cls(code=TimeoutErrorCode.USER_NOT_FOUND, context=TimeoutErrorContext())

    @classmethod
    def self_cancel(cls) -> Self:
        return cls(code=TimeoutErrorCode.SELF_CANCEL, context=TimeoutErrorContext())

    @classmethod
    def invalid_usage(cls, *, subcommand: TimeoutUsageSubcommand) -> Self:
        return cls(
            code=TimeoutErrorCode.INVALID_USAGE,
            context=TimeoutErrorContext(subcommand=subcommand),
        )
