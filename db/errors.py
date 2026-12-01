from pymongo.errors import PyMongoError


class DatabaseUnavailableError(RuntimeError):
    """Raised when a required database operation cannot complete because the database is unreachable or unconfigured."""


class TimeoutLookupError(DatabaseUnavailableError):
    """Raised when active timeout verification fails or times out."""


def is_database_error(*, exc: BaseException) -> bool:
    """Returns True when `exc` indicates database unavailability, connectivity loss, or query failure."""
    return isinstance(exc, DatabaseUnavailableError | PyMongoError | TimeoutError | ConnectionError)
