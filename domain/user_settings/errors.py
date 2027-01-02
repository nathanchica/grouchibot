"""Domain error type for user settings commands."""

from collections.abc import Iterable
from typing import Self

from domain.errors import DomainError
from domain.timezone import (
    InvalidTimezoneError,
    TimezoneErrorCode,
    TimezoneErrorContext,
)


class UserSettingsError(DomainError[TimezoneErrorCode, TimezoneErrorContext]):
    """Domain and validation exception for user settings commands."""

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
