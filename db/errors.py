from collections.abc import Mapping, Sequence
from typing import Final

from pymongo.errors import BulkWriteError, DuplicateKeyError, PyMongoError

DUPLICATE_KEY_ERROR_CODES: Final[frozenset[int]] = frozenset({11000, 11001, 12582})


class DatabaseUnavailableError(RuntimeError):
    """Raised when a required database operation cannot complete because the database is unreachable or unconfigured."""


class TimeoutLookupError(DatabaseUnavailableError):
    """Raised when active timeout verification fails or times out."""


class DuplicateRecordError(Exception):
    """Raised when a database write violates a unique key or idempotency constraint."""


def is_database_error(*, exc: BaseException) -> bool:
    """Returns True when `exc` indicates database unavailability, connectivity loss, or query failure."""
    return isinstance(exc, DatabaseUnavailableError | PyMongoError | TimeoutError | ConnectionError)


def is_duplicate_key_error(*, exc: BaseException) -> bool:
    """Returns True when `exc` is a non-transient MongoDB duplicate key error from single or bulk inserts."""
    if isinstance(exc, PyMongoError) and exc.has_error_label("TransientTransactionError"):
        return False
    if isinstance(exc, DuplicateKeyError):
        return True
    if not isinstance(exc, BulkWriteError):
        return False
    details = exc.details
    if not isinstance(details, Mapping) or details.get("writeConcernErrors"):
        return False
    write_errors = details.get("writeErrors")
    if not isinstance(write_errors, Sequence) or isinstance(write_errors, str | bytes) or not write_errors:
        return False
    return all(isinstance(err, Mapping) and err.get("code") in DUPLICATE_KEY_ERROR_CODES for err in write_errors)
