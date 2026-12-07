from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime

ClockFn = Callable[[], datetime]

_clock_override: ContextVar[ClockFn | None] = ContextVar("data_clock_override", default=None)


def ensure_utc_datetime(value: datetime) -> datetime:
    """Normalizes a datetime to timezone-aware UTC (treating naive datetimes as UTC).

    Args:
        value: Datetime instance to normalize.

    Returns:
        Timezone-aware UTC `datetime`.
    """
    if not isinstance(value, datetime):
        raise TypeError(f"Expected datetime, got {type(value).__name__}")
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def utc_now() -> datetime:
    """Returns the current timezone-aware UTC timestamp, respecting active clock overrides.

    Returns:
        Current timezone-aware UTC `datetime` from the active override or system clock.
    """
    clock = _clock_override.get()
    if clock is not None:
        return ensure_utc_datetime(clock())
    return datetime.now(UTC)


@contextmanager
def override_clock(clock: ClockFn) -> Iterator[None]:
    """Temporarily overrides `utc_now()` for the current async/thread context.

    Args:
        clock: Zero-argument callable returning the current `datetime`.

    Returns:
        Context manager that restores the previous clock state on exit.
    """
    if not callable(clock):
        raise TypeError(f"clock must be callable, got {type(clock).__name__}")
    token = _clock_override.set(clock)
    try:
        yield
    finally:
        _clock_override.reset(token)


@contextmanager
def freeze_time(timestamp: datetime) -> Iterator[datetime]:
    """Freezes `utc_now()` to a fixed UTC timestamp for the current async/thread context.

    Args:
        timestamp: Datetime to freeze `utc_now()` to (naive treated as UTC).

    Returns:
        Context manager yielding the normalized UTC `datetime` and restoring the clock on exit.
    """
    frozen = ensure_utc_datetime(timestamp)
    with override_clock(lambda: frozen):
        yield frozen


@contextmanager
def pin_clock() -> Iterator[datetime]:
    """Pins `utc_now()` to the current clock reading for the current async/thread context.

    Returns:
        Context manager yielding the pinned UTC `datetime` and restoring the clock on exit.
    """
    with freeze_time(utc_now()) as pinned:
        yield pinned
