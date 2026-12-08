from typing import Final

from sqlalchemy.exc import SQLAlchemyError

from data.client import DatabaseNotInitializedError

PG_UNIQUE_VIOLATION_SQLSTATE: Final[str] = "23505"
PG_CHECK_VIOLATION_SQLSTATE: Final[str] = "23514"


class DatabaseUnavailableError(RuntimeError):
    """Raised when a required database operation cannot complete because the database is unreachable or unconfigured."""


class DuplicateRecordError(Exception):
    """Raised when a database write violates a unique key or idempotency constraint."""


class RoleOverlapError(ValueError):
    """Raised when admin_role_ids and blocked_role_ids contain overlapping role IDs."""


class PartyCapacityError(ValueError):
    """Raised when adding members would exceed the maximum per-party member limit."""

    def __init__(
        self,
        *,
        max_members: int,
        current_count: int | None = None,
        requested_count: int | None = None,
    ) -> None:
        self.max_members = max_members
        self.current_count = current_count
        self.requested_count = requested_count
        super().__init__(f"Party cannot exceed {max_members} members")


class PartyLeaderCapacityError(ValueError):
    """Raised when adding leaders would exceed the maximum per-party leader limit."""

    def __init__(
        self,
        *,
        max_leaders: int,
        current_count: int | None = None,
        requested_count: int | None = None,
    ) -> None:
        self.max_leaders = max_leaders
        self.current_count = current_count
        self.requested_count = requested_count
        super().__init__(f"Party cannot exceed {max_leaders} leaders")


def get_pg_sqlstate(*, exc: BaseException) -> str | None:
    """Extracts the PostgreSQL 5-character SQLSTATE code from a DBAPI or SQLAlchemy exception."""
    direct = getattr(exc, "sqlstate", None)
    if isinstance(direct, str):
        return direct
    orig = getattr(exc, "orig", None)
    orig_state = getattr(orig, "sqlstate", None) if orig is not None else None
    return orig_state if isinstance(orig_state, str) else None


def get_pg_constraint_name(*, exc: BaseException) -> str | None:
    """Extracts the violating PostgreSQL constraint name from `diag.constraint_name` when present."""
    for candidate in (exc, getattr(exc, "orig", None)):
        if candidate is None:
            continue
        diag = getattr(candidate, "diag", None)
        constraint_name = getattr(diag, "constraint_name", None) if diag is not None else None
        if isinstance(constraint_name, str):
            return constraint_name
    return None


def is_unique_violation(*, exc: BaseException, constraint_name: str | None = None) -> bool:
    """Returns True when `exc` is a PostgreSQL unique violation (SQLSTATE `23505`), optionally matching constraint."""
    if get_pg_sqlstate(exc=exc) != PG_UNIQUE_VIOLATION_SQLSTATE:
        return False
    if constraint_name is None:
        return True
    return get_pg_constraint_name(exc=exc) == constraint_name


def is_check_violation(*, exc: BaseException, constraint_name: str | None = None) -> bool:
    """Returns True when `exc` is a PostgreSQL check violation (SQLSTATE `23514`), optionally matching constraint."""
    if get_pg_sqlstate(exc=exc) != PG_CHECK_VIOLATION_SQLSTATE:
        return False
    if constraint_name is None:
        return True
    return get_pg_constraint_name(exc=exc) == constraint_name


def is_database_error(*, exc: BaseException) -> bool:
    """Returns True when `exc` indicates database unavailability, connectivity loss, or query failure."""
    return isinstance(
        exc,
        DatabaseUnavailableError | DatabaseNotInitializedError | SQLAlchemyError | TimeoutError | ConnectionError,
    )
