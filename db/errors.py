from collections.abc import Sequence

from pymongo.errors import PyMongoError

from db.constants import FameSource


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
