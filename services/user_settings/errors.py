from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Self

from services.errors import ServiceError
from utils.timezone import (
    InvalidTimezoneError,
    TimezoneErrorCode,
    TimezoneErrorContext,
)


class UserSettingsErrorCode(StrEnum):
    """Domain-specific error codes for user settings."""

    UNKNOWN_SETTING = "user_settings_unknown_setting"
    INVALID_USAGE = "user_settings_invalid_usage"


@dataclass(frozen=True, slots=True)
class UserSettingsErrorContext:
    """Structured metadata attached to user settings domain errors."""

    raw_value: str | None = None
    setting: str | None = None


UserSettingsCode = UserSettingsErrorCode | TimezoneErrorCode
UserSettingsContext = UserSettingsErrorContext | TimezoneErrorContext


class UserSettingsError(ServiceError[UserSettingsCode, UserSettingsContext]):
    """Domain and validation exception for user settings commands and UI controls."""

    @classmethod
    def timezone(
        cls,
        *,
        code: TimezoneErrorCode,
        raw_value: str | None = None,
        suggestions: Iterable[str] = (),
        max_length: int | None = None,
    ) -> Self:
        return cls(
            code=code,
            context=TimezoneErrorContext(
                raw_value=raw_value,
                suggestions=tuple(suggestions),
                max_length=max_length,
            ),
        )

    @classmethod
    def from_timezone_error(cls, *, error: InvalidTimezoneError) -> Self:
        return cls(code=error.code, context=error.context)

    @classmethod
    def unknown_setting(cls, *, raw_value: str) -> Self:
        return cls(
            code=UserSettingsErrorCode.UNKNOWN_SETTING,
            context=UserSettingsErrorContext(raw_value=raw_value),
        )

    @classmethod
    def invalid_usage(cls, *, setting: str | None = None) -> Self:
        return cls(
            code=UserSettingsErrorCode.INVALID_USAGE,
            context=UserSettingsErrorContext(setting=setting),
        )
