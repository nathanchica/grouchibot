from collections.abc import Mapping, Sequence
from typing import Final

from pymongo.errors import BulkWriteError, DuplicateKeyError, PyMongoError

from db.constants import FameSource

DUPLICATE_KEY_ERROR_CODES: Final[frozenset[int]] = frozenset({11000, 11001, 12582})


class DatabaseUnavailableError(RuntimeError):
    """Raised when a required database operation cannot complete because the database is unreachable or unconfigured."""


class TimeoutLookupError(DatabaseUnavailableError):
    """Raised when active timeout verification fails or times out."""


class FameError(Exception):
    """Base exception for expected fame domain rule rejections."""


class SelfFameError(FameError):
    """Raised when a user attempts to adjust their own fame."""

    def __init__(self, *, action: str) -> None:
        self.action = action
        super().__init__(f"Cannot {action} own fame")


class DuplicateFameActionError(FameError):
    """Raised when a user repeats a fame action for an already-recorded source."""

    def __init__(self, *, source: FameSource, target_ids: Sequence[str]) -> None:
        self.source = source
        self.target_ids = tuple(target_ids)
        super().__init__(f"Duplicate fame action for source {source.value}")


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
