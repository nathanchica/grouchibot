"""Typed domain validation errors for guild application waitlist operations."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Self

from services.errors import ServiceError


class WaitlistErrorCode(StrEnum):
    """Structured error codes for guild application waitlist capacity, membership, and positioning."""

    WAITLIST_FULL = "guild_application_waitlist_full"
    APPLICATION_ALREADY_WAITLISTED = "guild_application_waitlist_already_waitlisted"
    APPLICATION_NOT_WAITLISTED = "guild_application_waitlist_not_waitlisted"
    INVALID_POSITION = "guild_application_waitlist_invalid_position"
    POSITION_OUT_OF_RANGE = "guild_application_waitlist_position_out_of_range"


@dataclass(frozen=True, slots=True, kw_only=True)
class WaitlistErrorContext:
    """Structured metadata attached to guild application waitlist errors."""

    application_id: int | None = None
    current_position: int | None = None
    target_position: int | None = None
    waitlist_size: int | None = None
    min_position: int | None = None
    max_position: int | None = None
    max_size: int | None = None
    raw_position: str | None = None


class WaitlistError(ServiceError[WaitlistErrorCode, WaitlistErrorContext]):
    """Domain validation error raised for invalid guild application waitlist operations."""

    @classmethod
    def waitlist_full(
        cls,
        *,
        waitlist_size: int,
        max_size: int,
    ) -> Self:
        return cls(
            code=WaitlistErrorCode.WAITLIST_FULL,
            context=WaitlistErrorContext(
                waitlist_size=waitlist_size,
                max_size=max_size,
            ),
        )

    @classmethod
    def application_already_waitlisted(
        cls,
        *,
        application_id: int,
        current_position: int,
        waitlist_size: int,
    ) -> Self:
        return cls(
            code=WaitlistErrorCode.APPLICATION_ALREADY_WAITLISTED,
            context=WaitlistErrorContext(
                application_id=application_id,
                current_position=current_position,
                waitlist_size=waitlist_size,
            ),
        )

    @classmethod
    def application_not_waitlisted(
        cls,
        *,
        application_id: int,
        waitlist_size: int,
    ) -> Self:
        return cls(
            code=WaitlistErrorCode.APPLICATION_NOT_WAITLISTED,
            context=WaitlistErrorContext(
                application_id=application_id,
                waitlist_size=waitlist_size,
            ),
        )

    @classmethod
    def invalid_position(
        cls,
        *,
        raw_position: str,
        waitlist_size: int | None = None,
        min_position: int = 1,
        max_position: int | None = None,
    ) -> Self:
        return cls(
            code=WaitlistErrorCode.INVALID_POSITION,
            context=WaitlistErrorContext(
                raw_position=raw_position,
                waitlist_size=waitlist_size,
                min_position=min_position,
                max_position=max_position,
            ),
        )

    @classmethod
    def position_out_of_range(
        cls,
        *,
        target_position: int | None,
        min_position: int,
        max_position: int,
        waitlist_size: int | None = None,
    ) -> Self:
        return cls(
            code=WaitlistErrorCode.POSITION_OUT_OF_RANGE,
            context=WaitlistErrorContext(
                target_position=target_position,
                waitlist_size=waitlist_size,
                min_position=min_position,
                max_position=max_position,
            ),
        )
