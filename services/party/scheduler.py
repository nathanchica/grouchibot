import asyncio
import contextlib
import logging
import math
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Final

from data.common.validators import ensure_utc_datetime

logger = logging.getLogger(__name__)

# Cap error backoff at 15m: bounds post-outage role-cleanup lag and avoids 60s error-alert spam without adding
# periodic DB health polling, stays above Neon's 5m suspend window, and leaves active traffic covered by lazy pruning
# and temp-member mutation wakeups.
DEFAULT_INITIAL_ERROR_BACKOFF_SECONDS: Final[float] = 60.0
DEFAULT_MAX_ERROR_BACKOFF_SECONDS: Final[float] = 900.0
DEFAULT_MAX_SLEEP_SLICE_SECONDS: Final[float] = 3600.0

type SweepFn = Callable[[datetime], Awaitable[object]]
type NextExpiryFn = Callable[[], Awaitable[datetime | None]]
type WaitUntilReadyFn = Callable[[], Awaitable[object]]
type IsClientInitializedFn = Callable[[], bool]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _min_optional_datetime(*, first: datetime | None, second: datetime | None) -> datetime | None:
    if first is None:
        return second
    if second is None:
        return first
    return first if first <= second else second


def _validate_positive_float(value: float, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a positive finite number")
    return float(value)


class PartyExpirationScheduler:
    """Event-driven background scheduler that sweeps expired temporary party members on demand."""

    def __init__(
        self,
        *,
        sweep_fn: SweepFn,
        next_expiry_fn: NextExpiryFn,
        wait_until_ready_fn: WaitUntilReadyFn | None = None,
        is_client_initialized_fn: IsClientInitializedFn | None = None,
        now_fn: Callable[[], datetime] = _utc_now,
        initial_error_backoff_seconds: float = DEFAULT_INITIAL_ERROR_BACKOFF_SECONDS,
        max_error_backoff_seconds: float = DEFAULT_MAX_ERROR_BACKOFF_SECONDS,
        max_sleep_slice_seconds: float = DEFAULT_MAX_SLEEP_SLICE_SECONDS,
    ) -> None:
        validated_initial_backoff = _validate_positive_float(
            initial_error_backoff_seconds,
            name="initial_error_backoff_seconds",
        )
        validated_max_backoff = _validate_positive_float(
            max_error_backoff_seconds,
            name="max_error_backoff_seconds",
        )
        if validated_max_backoff < validated_initial_backoff:
            raise ValueError("max_error_backoff_seconds must be at least initial_error_backoff_seconds")
        validated_sleep_slice = _validate_positive_float(
            max_sleep_slice_seconds,
            name="max_sleep_slice_seconds",
        )

        self._sweep_fn = sweep_fn
        self._next_expiry_fn = next_expiry_fn
        self._wait_until_ready_fn = wait_until_ready_fn
        self._is_client_initialized_fn = is_client_initialized_fn
        self._now_fn = now_fn
        self._initial_error_backoff_seconds = validated_initial_backoff
        self._max_error_backoff_seconds = validated_max_backoff
        self._max_sleep_slice_seconds = validated_sleep_slice

        self._stop_event: asyncio.Event | None = None
        self._wake_event: asyncio.Event | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._closed: bool = False
        self._next_expires_at: datetime | None = None
        self._notified_earliest: datetime | None = None
        self._needs_db_sync: bool = True
        self._db_op_in_flight: bool = False
        self._invalidated_during_db_op: bool = False
        self._consecutive_errors: int = 0

    @property
    def is_running(self) -> bool:
        """Returns True when the background scheduler task is active."""
        return self._worker_task is not None and not self._worker_task.done()

    @property
    def next_expires_at(self) -> datetime | None:
        """Returns the earliest currently scheduled expiration timestamp, if any."""
        return self._next_expires_at

    def start(self) -> None:
        """Starts the background expiration scheduler task on the active event loop."""
        if self._closed:
            raise RuntimeError("Cannot start a closed PartyExpirationScheduler.")
        if self.is_running:
            return

        loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._worker_task = loop.create_task(
            self._worker_loop(),
            name="grouchibot-party-expiration-scheduler",
        )

    def notify_expiry(self, *, expires_at: datetime) -> None:
        """Records a newly persisted temporary membership expiration and wakes the scheduler if earlier."""
        if self._closed:
            return
        normalized = ensure_utc_datetime(expires_at)
        self._notified_earliest = _min_optional_datetime(first=self._notified_earliest, second=normalized)
        is_earlier = self._next_expires_at is None or normalized < self._next_expires_at
        if is_earlier:
            self._next_expires_at = normalized
        if (is_earlier or self._needs_db_sync) and self._wake_event is not None:
            self._wake_event.set()

    def invalidate_expiry(self, *, cleared_expires_at: datetime | None = None) -> None:
        """Invalidates the cached deadline when a temporary membership is removed or cleared."""
        if self._closed:
            return
        normalized = ensure_utc_datetime(cleared_expires_at) if cleared_expires_at is not None else None
        if self._db_op_in_flight:
            self._invalidated_during_db_op = True
            self._needs_db_sync = True
            if self._wake_event is not None:
                self._wake_event.set()
            return
        if self._needs_db_sync:
            if self._wake_event is not None:
                self._wake_event.set()
            return
        if self._next_expires_at is None:
            return
        if normalized is not None and normalized > self._next_expires_at:
            return
        self._needs_db_sync = True
        if self._wake_event is not None:
            self._wake_event.set()

    def _compute_error_backoff(self) -> float:
        self._consecutive_errors += 1
        exponent = min(self._consecutive_errors - 1, 30)
        return min(self._max_error_backoff_seconds, self._initial_error_backoff_seconds * (2**exponent))

    async def _sleep_until_stopped(self, *, seconds: float) -> None:
        if self._stop_event is None or self._stop_event.is_set() or seconds <= 0:
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)

    async def _sleep_db_error_backoff(self, *, seconds: float) -> None:
        if (
            self._stop_event is None
            or self._wake_event is None
            or self._stop_event.is_set()
            or self._notified_earliest is not None
            or self._invalidated_during_db_op
            or seconds <= 0
        ):
            return
        self._wake_event.clear()
        if self._stop_event.is_set() or self._notified_earliest is not None or self._invalidated_during_db_op:
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._wake_event.wait(), timeout=seconds)

    async def _sync_from_db(self) -> bool:
        self._notified_earliest = None
        self._invalidated_during_db_op = False
        self._db_op_in_flight = True
        try:
            raw_next = await self._next_expiry_fn()
        except Exception:
            logger.exception("Failed to load next party member expiration")
            return False
        finally:
            self._db_op_in_flight = False

        db_next = ensure_utc_datetime(raw_next) if raw_next is not None else None
        notified = self._notified_earliest
        self._notified_earliest = None
        invalidated = self._invalidated_during_db_op
        self._invalidated_during_db_op = False
        self._next_expires_at = _min_optional_datetime(first=db_next, second=notified)
        self._needs_db_sync = invalidated
        return True

    async def _run_sweep_and_refresh(self, *, sweep_time: datetime) -> tuple[bool, bool]:
        self._notified_earliest = None
        self._invalidated_during_db_op = False
        self._db_op_in_flight = True
        try:
            await self._sweep_fn(sweep_time)
            raw_next = await self._next_expiry_fn()
        except Exception:
            logger.exception("Background party expiration sweep failed")
            self._needs_db_sync = True
            return False, False
        finally:
            self._db_op_in_flight = False

        db_next = ensure_utc_datetime(raw_next) if raw_next is not None else None
        notified = self._notified_earliest
        self._notified_earliest = None
        invalidated = self._invalidated_during_db_op
        self._invalidated_during_db_op = False
        merged_next = _min_optional_datetime(first=db_next, second=notified)
        self._next_expires_at = merged_next
        if invalidated:
            self._needs_db_sync = True
            return True, False
        if merged_next is not None and merged_next <= sweep_time:
            logger.warning(
                "Next party member expiration %s is at or before sweep cutoff %s; backing off",
                merged_next.isoformat(),
                sweep_time.isoformat(),
            )
            return True, True
        return True, False

    async def _worker_loop(self) -> None:
        stop_event = self._stop_event
        wake_event = self._wake_event
        if stop_event is None or wake_event is None:
            return

        if self._wait_until_ready_fn is not None:
            await self._wait_until_ready_fn()
            if stop_event.is_set():
                return

        while not stop_event.is_set():
            if self._is_client_initialized_fn is not None and not self._is_client_initialized_fn():
                self._needs_db_sync = True
                await self._sleep_until_stopped(seconds=self._compute_error_backoff())
                continue

            if self._needs_db_sync:
                if not await self._sync_from_db():
                    await self._sleep_db_error_backoff(seconds=self._compute_error_backoff())
                    continue
                self._consecutive_errors = 0

            target = self._next_expires_at
            if target is None:
                wake_event.clear()
                if stop_event.is_set():
                    break
                if self._needs_db_sync or self._next_expires_at is not None:
                    continue
                await wake_event.wait()
                continue

            curr_time = ensure_utc_datetime(self._now_fn())
            remaining = (target - curr_time).total_seconds()
            if remaining > 0:
                wake_event.clear()
                if stop_event.is_set():
                    break
                if self._needs_db_sync or self._next_expires_at != target:
                    continue
                sleep_seconds = min(remaining, self._max_sleep_slice_seconds)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(wake_event.wait(), timeout=sleep_seconds)
                continue

            ok, needs_backoff = await self._run_sweep_and_refresh(sweep_time=curr_time)
            if not ok:
                await self._sleep_db_error_backoff(seconds=self._compute_error_backoff())
                continue
            if needs_backoff:
                await self._sleep_until_stopped(seconds=self._compute_error_backoff())
                continue
            self._consecutive_errors = 0

    async def aclose(self) -> None:
        """Stops the background scheduler task and waits for it to exit."""
        if self._closed and self._worker_task is None:
            return
        self._closed = True

        stop_event = self._stop_event
        if stop_event is not None:
            stop_event.set()
        wake_event = self._wake_event
        if wake_event is not None:
            wake_event.set()

        worker_task = self._worker_task
        self._worker_task = None
        self._stop_event = None
        self._wake_event = None
        if worker_task is not None and not worker_task.done():
            worker_task.cancel()
            try:
                await worker_task
            except asyncio.CancelledError:
                current_task = asyncio.current_task()
                if current_task is not None and current_task.cancelling() > 0:
                    raise
            except Exception:
                logger.warning("Party expiration scheduler exited with error during shutdown", exc_info=True)


_scheduler: PartyExpirationScheduler | None = None


def set_party_expiration_scheduler(scheduler: PartyExpirationScheduler | None) -> None:
    """Sets the process-wide `PartyExpirationScheduler` instance (or `None` to disable)."""
    global _scheduler
    _scheduler = scheduler


def get_party_expiration_scheduler() -> PartyExpirationScheduler | None:
    """Returns the currently active `PartyExpirationScheduler`, or `None` when disabled."""
    return _scheduler


def notify_party_member_expiration(*, expires_at: datetime | None) -> None:
    """Notifies the active scheduler of a newly persisted temporary membership expiration."""
    scheduler = _scheduler
    if scheduler is None or expires_at is None:
        return
    try:
        scheduler.notify_expiry(expires_at=expires_at)
    except Exception:
        logger.debug("Ignored party expiration scheduler notification failure", exc_info=True)


def invalidate_party_member_expiration(*, cleared_expires_at: datetime | None = None) -> None:
    """Invalidates the active scheduler's cached deadline when a temporary membership is removed or cleared."""
    scheduler = _scheduler
    if scheduler is None:
        return
    try:
        scheduler.invalidate_expiry(cleared_expires_at=cleared_expires_at)
    except Exception:
        logger.debug("Ignored party expiration scheduler invalidation failure", exc_info=True)
