"""Typed domain validation errors for guild application templates and preferred names."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Self

from services.errors import ServiceError


class PreferredNameErrorCode(StrEnum):
    """Structured error codes for guild application preferred name normalization."""

    EMPTY = "guild_application_preferred_name_empty"
    TOO_LONG = "guild_application_preferred_name_too_long"


@dataclass(frozen=True, slots=True, kw_only=True)
class PreferredNameErrorContext:
    """Structured metadata attached to preferred name validation failures."""

    min_length: int
    max_length: int
    actual_length: int | None = None


class PreferredNameError(ServiceError[PreferredNameErrorCode, PreferredNameErrorContext]):
    """Domain validation error raised when a preferred name is empty or exceeds the length cap."""

    @classmethod
    def empty(
        cls,
        *,
        min_length: int,
        max_length: int,
    ) -> Self:
        return cls(
            code=PreferredNameErrorCode.EMPTY,
            context=PreferredNameErrorContext(
                min_length=min_length,
                max_length=max_length,
            ),
        )

    @classmethod
    def too_long(
        cls,
        *,
        actual_length: int,
        min_length: int,
        max_length: int,
    ) -> Self:
        return cls(
            code=PreferredNameErrorCode.TOO_LONG,
            context=PreferredNameErrorContext(
                min_length=min_length,
                max_length=max_length,
                actual_length=actual_length,
            ),
        )
