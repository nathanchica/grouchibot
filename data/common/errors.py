from datetime import date
from typing import Final

from psycopg import errors as psycopg_errors
from sqlalchemy.exc import (
    DataError,
    DBAPIError,
    DisconnectionError,
    IntegrityError,
    OperationalError,
    ProgrammingError,
    SQLAlchemyError,
)
from sqlalchemy.exc import (
    TimeoutError as SATimeoutError,
)

from data.client import DatabaseNotInitializedError

PG_UNIQUE_VIOLATION_SQLSTATE: Final[str] = "23505"
PG_FOREIGN_KEY_VIOLATION_SQLSTATE: Final[str] = "23503"
PG_CHECK_VIOLATION_SQLSTATE: Final[str] = "23514"
PG_EXCLUSION_VIOLATION_SQLSTATE: Final[str] = "23P01"
PG_SERIALIZATION_FAILURE_SQLSTATE: Final[str] = "40001"
PG_DEADLOCK_DETECTED_SQLSTATE: Final[str] = "40P01"
PG_ADMIN_SHUTDOWN_SQLSTATE: Final[str] = "57P01"
PG_CRASH_SHUTDOWN_SQLSTATE: Final[str] = "57P02"
PG_CANNOT_CONNECT_NOW_SQLSTATE: Final[str] = "57P03"
PG_IDLE_SESSION_TIMEOUT_SQLSTATE: Final[str] = "57P05"
PG_TOO_MANY_CONNECTIONS_SQLSTATE: Final[str] = "53300"
PG_RETRYABLE_CONCURRENCY_SQLSTATES: Final[frozenset[str]] = frozenset(
    {PG_SERIALIZATION_FAILURE_SQLSTATE, PG_DEADLOCK_DETECTED_SQLSTATE}
)
PG_RETRYABLE_CONNECTION_SQLSTATES: Final[frozenset[str]] = frozenset(
    {
        PG_ADMIN_SHUTDOWN_SQLSTATE,
        PG_CRASH_SHUTDOWN_SQLSTATE,
        PG_CANNOT_CONNECT_NOW_SQLSTATE,
        PG_IDLE_SESSION_TIMEOUT_SQLSTATE,
        PG_TOO_MANY_CONNECTIONS_SQLSTATE,
    }
)
_NON_RETRYABLE_TIMEOUT_ERRORS: Final[tuple[type[BaseException], ...]] = (
    TimeoutError,
    SATimeoutError,
    psycopg_errors.ConnectionTimeout,
    psycopg_errors.CancellationTimeout,
)
_DEFINITE_ROLLBACK_SQLSTATES: Final[frozenset[str]] = frozenset(
    {
        "40000",
        PG_SERIALIZATION_FAILURE_SQLSTATE,
        "40002",
        PG_DEADLOCK_DETECTED_SQLSTATE,
    }
)
_DEFINITE_ROLLBACK_SQLSTATE_PREFIXES: Final[tuple[str, ...]] = ("22", "23", "25", "42")
_COMMIT_AMBIGUOUS_ATTR: Final[str] = "_grouchibot_commit_ambiguous"


class DatabaseUnavailableError(RuntimeError):
    """Raised when a required database operation cannot complete because the database is unreachable or unconfigured."""


class CommitAmbiguousError(DatabaseUnavailableError):
    """Raised when a transaction fails during COMMIT with an ambiguous server outcome."""


class DuplicateRecordError(Exception):
    """Raised when a database write violates a unique key or idempotency constraint."""


class UserCharacterAlreadyRegisteredError(DuplicateRecordError):
    """Raised when a character name is already registered globally by another user."""

    def __init__(self, *, name: str, owner_user_id: int | None = None) -> None:
        self.name = name
        self.owner_user_id = owner_user_id
        if owner_user_id is not None:
            message = f"Character '{name}' is already registered by user '{owner_user_id}'"
        else:
            message = f"Character '{name}' is already registered by another user"
        super().__init__(message)


class PartyChannelAlreadyAssignedError(DuplicateRecordError):
    """Raised when a Discord channel or thread is already attached to another party in the server."""

    def __init__(
        self,
        *,
        channel_id: int,
        owner_alias: str | None = None,
    ) -> None:
        self.channel_id = channel_id
        self.owner_alias = owner_alias
        if owner_alias is not None:
            message = f"Channel '{channel_id}' is already assigned to party '{owner_alias}'"
        else:
            message = f"Channel '{channel_id}' is already assigned to another party"
        super().__init__(message)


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


class UserCharacterCapacityError(ValueError):
    """Raised when adding characters would exceed the maximum per-user character limit."""

    def __init__(
        self,
        *,
        max_characters: int,
        current_count: int | None = None,
        requested_count: int | None = None,
    ) -> None:
        self.max_characters = max_characters
        self.current_count = current_count
        self.requested_count = requested_count
        super().__init__(f"User cannot exceed {max_characters} characters")


class GuildRosterWatchCapacityError(ValueError):
    """Raised when registering a guild would exceed the maximum per-server watched guild limit."""

    def __init__(
        self,
        *,
        max_guilds: int,
        current_count: int | None = None,
        requested_count: int | None = None,
    ) -> None:
        self.max_guilds = max_guilds
        self.current_count = current_count
        self.requested_count = requested_count
        super().__init__(f"Server cannot watch more than {max_guilds} guilds")


class UserTimezoneRequiredError(ValueError):
    """Raised when saving availability without a configured user timezone."""

    def __init__(self, *, user_id: int) -> None:
        self.user_id = user_id
        super().__init__(f"User '{user_id}' must configure a timezone before saving availability")


class UserAvailabilityOverrideCapacityError(ValueError):
    """Raised when saving overrides would exceed the maximum per-user active override limit."""

    def __init__(
        self,
        *,
        max_overrides: int,
        current_count: int | None = None,
        requested_count: int | None = None,
    ) -> None:
        self.max_overrides = max_overrides
        self.current_count = current_count
        self.requested_count = requested_count
        super().__init__(f"User cannot exceed {max_overrides} availability overrides")


class UserAvailabilityOverrideSpanError(ValueError):
    """Raised when an availability override window or merged span exceeds 24 hours."""

    def __init__(
        self,
        *,
        max_minutes: int = 1440,
        override_date: date | None = None,
        merged: bool = False,
    ) -> None:
        self.max_minutes = max_minutes
        self.override_date = override_date
        self.merged = merged
        label = "merged override window duration" if merged else "override window duration"
        super().__init__(f"{label} cannot exceed {max_minutes} minutes")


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


def _is_pg_violation(*, exc: BaseException, sqlstate: str, constraint_name: str | None = None) -> bool:
    """Returns True when `exc` matches `sqlstate` and (if provided) `constraint_name`."""
    if get_pg_sqlstate(exc=exc) != sqlstate:
        return False
    if constraint_name is None:
        return True
    return get_pg_constraint_name(exc=exc) == constraint_name


def is_unique_violation(*, exc: BaseException, constraint_name: str | None = None) -> bool:
    """Returns True when `exc` is a PostgreSQL unique violation (SQLSTATE `23505`), optionally matching constraint."""
    return _is_pg_violation(
        exc=exc,
        sqlstate=PG_UNIQUE_VIOLATION_SQLSTATE,
        constraint_name=constraint_name,
    )


def is_check_violation(*, exc: BaseException, constraint_name: str | None = None) -> bool:
    """Returns True when `exc` is a PostgreSQL check violation (SQLSTATE `23514`), optionally matching constraint."""
    return _is_pg_violation(
        exc=exc,
        sqlstate=PG_CHECK_VIOLATION_SQLSTATE,
        constraint_name=constraint_name,
    )


def is_exclusion_violation(*, exc: BaseException, constraint_name: str | None = None) -> bool:
    """Returns True when `exc` is a PostgreSQL exclusion violation (`23P01`), optionally matching constraint."""
    return _is_pg_violation(
        exc=exc,
        sqlstate=PG_EXCLUSION_VIOLATION_SQLSTATE,
        constraint_name=constraint_name,
    )


def is_foreign_key_violation(*, exc: BaseException, constraint_name: str | None = None) -> bool:
    """Returns True when `exc` is a PostgreSQL foreign-key violation (`23503`), optionally matching constraint."""
    return _is_pg_violation(
        exc=exc,
        sqlstate=PG_FOREIGN_KEY_VIOLATION_SQLSTATE,
        constraint_name=constraint_name,
    )


def is_database_error(*, exc: BaseException) -> bool:
    """Returns True when `exc` indicates database unavailability, connectivity loss, or query failure."""
    return isinstance(
        exc,
        DatabaseUnavailableError | DatabaseNotInitializedError | SQLAlchemyError | TimeoutError | ConnectionError,
    )


def is_retryable_concurrency_error(*, exc: BaseException) -> bool:
    """Returns True for transient PostgreSQL serialization failure (`40001`) or deadlock (`40P01`)."""
    return get_pg_sqlstate(exc=exc) in PG_RETRYABLE_CONCURRENCY_SQLSTATES


def is_retryable_connection_error(*, exc: BaseException) -> bool:
    """Returns True for transient connection drops/outages, excluding integrity, syntax, and timeout failures."""
    if isinstance(
        exc,
        DatabaseNotInitializedError
        | DatabaseUnavailableError
        | IntegrityError
        | DataError
        | ProgrammingError
        | TimeoutError
        | SATimeoutError
        | psycopg_errors.ConnectionTimeout
        | psycopg_errors.CancellationTimeout,
    ):
        return False

    orig = getattr(exc, "orig", None)
    if any(
        isinstance(candidate, _NON_RETRYABLE_TIMEOUT_ERRORS)
        for candidate in (orig, exc.__cause__, getattr(orig, "__cause__", None))
    ):
        return False

    sqlstate = get_pg_sqlstate(exc=exc)
    if sqlstate is not None:
        if sqlstate in PG_RETRYABLE_CONCURRENCY_SQLSTATES:
            return False
        return sqlstate.startswith("08") or sqlstate in PG_RETRYABLE_CONNECTION_SQLSTATES

    if isinstance(exc, DisconnectionError | ConnectionError):
        return True
    if isinstance(exc, DBAPIError) and exc.connection_invalidated:
        return True
    return isinstance(exc, OperationalError)


def is_retryable_database_error(*, exc: BaseException, allow_connection_errors: bool = True) -> bool:
    """Returns True when `exc` is safe to retry under concurrency and optional connection-loss rules."""
    if is_retryable_concurrency_error(exc=exc):
        return True
    if allow_connection_errors:
        return is_retryable_connection_error(exc=exc)
    return False


def is_definite_rollback_error(*, exc: BaseException) -> bool:
    """Returns True when PostgreSQL explicitly reported that the transaction rolled back."""
    sqlstate = get_pg_sqlstate(exc=exc)
    if sqlstate is None:
        return False
    return sqlstate in _DEFINITE_ROLLBACK_SQLSTATES or sqlstate.startswith(_DEFINITE_ROLLBACK_SQLSTATE_PREFIXES)


def mark_commit_ambiguous(exc: BaseException) -> BaseException:
    """Marks `exc` as having failed during COMMIT with an ambiguous server outcome."""
    try:
        setattr(exc, _COMMIT_AMBIGUOUS_ATTR, True)
        return exc
    except AttributeError:
        wrapped = CommitAmbiguousError("Transaction commit outcome is ambiguous")
        wrapped.__cause__ = exc
        return wrapped


def is_commit_ambiguous_error(*, exc: BaseException) -> bool:
    """Returns True when `exc` (or its cause/context chain) has an ambiguous transaction commit outcome."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, CommitAmbiguousError) or getattr(current, _COMMIT_AMBIGUOUS_ATTR, False) is True:
            return True
        current = current.__cause__ if current.__cause__ is not None else current.__context__
    return False
