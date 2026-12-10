from dataclasses import dataclass
from enum import StrEnum
from typing import Self

from services.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from services.errors import ServiceError


class ClassicRankErrorCode(StrEnum):
    """Domain-specific error codes for ClassicRank API interactions."""

    INVALID_NAME = "classicrank_invalid_name"
    NOT_FOUND = "classicrank_not_found"
    RATE_LIMITED = "classicrank_rate_limited"
    AUTH_FAILED = "classicrank_auth_failed"
    UPSTREAM_UNAVAILABLE = "classicrank_upstream_unavailable"
    INVALID_RESPONSE = "classicrank_invalid_response"


@dataclass(frozen=True, slots=True)
class ClassicRankErrorContext:
    """Structured metadata attached to ClassicRank API errors."""

    name: str | None = None
    world: str | None = None
    status_code: int | None = None
    retry_after_seconds: float | None = None
    reason: str | None = None


class ClassicRankError(ServiceError[ClassicRankErrorCode, ClassicRankErrorContext]):
    """Exception raised for ClassicRank lookup validation, HTTP, and payload failures."""

    @classmethod
    def invalid_name(cls, *, name: str | None = None, reason: str | None = None) -> Self:
        return cls(
            code=ClassicRankErrorCode.INVALID_NAME,
            context=ClassicRankErrorContext(name=name, reason=reason),
        )

    @classmethod
    def not_found(cls, *, name: str, world: str = CLASSICRANK_DEFAULT_WORLD) -> Self:
        return cls(
            code=ClassicRankErrorCode.NOT_FOUND,
            context=ClassicRankErrorContext(name=name, world=world),
        )

    @classmethod
    def rate_limited(
        cls,
        *,
        retry_after_seconds: float | None = None,
        name: str | None = None,
        world: str | None = None,
    ) -> Self:
        return cls(
            code=ClassicRankErrorCode.RATE_LIMITED,
            context=ClassicRankErrorContext(
                name=name,
                world=world,
                status_code=429,
                retry_after_seconds=retry_after_seconds,
            ),
        )

    @classmethod
    def auth_failed(cls, *, status_code: int, reason: str | None = None) -> Self:
        return cls(
            code=ClassicRankErrorCode.AUTH_FAILED,
            context=ClassicRankErrorContext(status_code=status_code, reason=reason),
        )

    @classmethod
    def upstream_unavailable(cls, *, status_code: int | None = None, reason: str | None = None) -> Self:
        return cls(
            code=ClassicRankErrorCode.UPSTREAM_UNAVAILABLE,
            context=ClassicRankErrorContext(status_code=status_code, reason=reason),
        )

    @classmethod
    def invalid_response(cls, *, reason: str | None = None, status_code: int | None = None) -> Self:
        return cls(
            code=ClassicRankErrorCode.INVALID_RESPONSE,
            context=ClassicRankErrorContext(status_code=status_code, reason=reason),
        )
