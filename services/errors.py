from dataclasses import MISSING, dataclass, fields, is_dataclass
from enum import StrEnum
from typing import Final, Literal

from data.common.errors import DatabaseUnavailableError as DatabaseUnavailableError
from data.common.errors import is_database_error as is_database_error


class ServerConfigLookupError(DatabaseUnavailableError):
    """Raised when server configuration cannot be loaded due to a database failure."""


class TimeoutLookupError(DatabaseUnavailableError):
    """Raised when an active user timeout lookup fails due to a database failure."""


class CommonErrorCode(StrEnum):
    """Cross-domain error codes shared across features."""

    ADMIN_PERMISSION_REQUIRED = "admin_permission_required"
    GUILD_ONLY = "guild_only"


@dataclass(frozen=True, slots=True)
class EmptyErrorContext:
    """Empty context payload for errors carrying no extra structured fields."""


EMPTY_ERROR_CONTEXT: Final[EmptyErrorContext] = EmptyErrorContext()


def _format_error_debug_string(*, code: StrEnum, context: object) -> str:
    """Formats a concise diagnostic representation from `code` and non-default `context` fields."""
    if not is_dataclass(context) or isinstance(context, type):
        return str(code)

    parts: list[str] = []
    for field in fields(context):
        value = getattr(context, field.name)
        if field.default is not MISSING and value == field.default:
            continue
        if value is None or value == ():
            continue
        parts.append(f"{field.name}={value!r}")

    if not parts:
        return str(code)
    return f"{code}({', '.join(parts)})"


class ServiceError[CodeT: StrEnum, ContextT](Exception):
    """Base exception for expected domain, validation, and authorization rule rejections."""

    code: CodeT
    context: ContextT

    def __init__(self, *, code: CodeT, context: ContextT) -> None:
        self.code = code
        self.context = context
        super().__init__(_format_error_debug_string(code=code, context=context))


class AdminPermissionError(ServiceError[Literal[CommonErrorCode.ADMIN_PERMISSION_REQUIRED], EmptyErrorContext]):
    """Raised when a user lacks server admin permissions for an action."""

    def __init__(self) -> None:
        super().__init__(
            code=CommonErrorCode.ADMIN_PERMISSION_REQUIRED,
            context=EMPTY_ERROR_CONTEXT,
        )


class RestrictionVerificationError(RuntimeError):
    """Raised when a user's guild roles cannot be verified against a configured role blocklist."""
