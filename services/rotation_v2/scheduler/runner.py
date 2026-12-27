"""Event-driven background wake scheduler for rotation v2 with zero idle DB polling."""

import asyncio
import contextlib
import inspect
import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from datetime import datetime
from typing import Final
from uuid import UUID

from data.common.validators import ensure_utc_datetime, validate_positive_float
from data.rotation_v2.constants import WAKE_KIND_PRIORITY, RotationWakeKind
from data.rotation_v2.protocols import RotationUnitOfWorkFactory
from data.rotation_v2.types import NextWakeDescriptor
from services.rotation_v2.effects import RotationEffectDispatcher, SchedulerWakeEffect, StickyBoardEffect
from services.rotation_v2.eligibility import SchedulingCandidateLoaderProtocol
from services.rotation_v2.grid import resolve_utc_now
from services.rotation_v2.scheduler.dispatch import (
    dispatch_due_wake,
    load_next_rotation_wake,
)
from services.rotation_v2.scheduler.maintenance import recover_running_rotations_on_startup
from services.rotation_v2.scheduler.types import (
    IsClientInitializedFn,
    MembershipSnapshotProvider,
    RotationStartupRecoveryResult,
    StartupRecoveryCallback,
    WaitUntilReadyFn,
    WakeDispatchCallback,
)
from services.rotation_v2.sticky import StickyBoardStoreProtocol
from utils.validation import is_strict_int

logger = logging.getLogger(__name__)

DEFAULT_UNINITIALIZED_RETRY_SECONDS: Final[float] = 5.0
DEFAULT_INITIAL_ERROR_BACKOFF_SECONDS: Final[float] = 5.0
DEFAULT_MAX_ERROR_BACKOFF_SECONDS: Final[float] = 300.0
DEFAULT_MAX_SLEEP_SLICE_SECONDS: Final[float] = 3600.0
DEFAULT_MAX_NO_CHANGE_STREAK: Final[int] = 3
DEFAULT_MAX_STARTUP_RECOVERY_RETRIES: Final[int] = 3

# Suppresses re-entrant self-notifications emitted by a scheduler's own recovery/dispatch pass
# while leaving concurrent external tasks free to notify newer earlier wakes.
_SUPPRESS_SELF_WAKE_SCHEDULER: ContextVar["RotationWakeScheduler | None"] = ContextVar(
    "_suppress_self_wake_scheduler",
    default=None,
)


def _wake_sort_key(wake: NextWakeDescriptor) -> tuple[datetime, int, str, str]:
    """Returns the deterministic priority sort key matching `wakes.py`."""
    return (
        ensure_utc_datetime(wake.wake_at_utc),
        WAKE_KIND_PRIORITY[wake.wake_kind],
        str(wake.rotation_id or ""),
        str(wake.target_id or ""),
    )


def _earlier_wake(
    *,
    first: NextWakeDescriptor | None,
    second: NextWakeDescriptor | None,
) -> NextWakeDescriptor | None:
    """Returns the earlier wake by sort key, preferring `first` on ties."""
    if first is None:
        return second
    if second is None:
        return first
    return first if _wake_sort_key(first) <= _wake_sort_key(second) else second


def _is_strictly_earlier(
    *,
    candidate: NextWakeDescriptor,
    current: NextWakeDescriptor | None,
) -> bool:
    """Returns True when `candidate` has a strictly earlier timestamp or higher kind priority."""
    if current is None:
        return True
    candidate_key = (ensure_utc_datetime(candidate.wake_at_utc), WAKE_KIND_PRIORITY[candidate.wake_kind])
    current_key = (ensure_utc_datetime(current.wake_at_utc), WAKE_KIND_PRIORITY[current.wake_kind])
    return candidate_key < current_key


def _wake_identity_key(wake: NextWakeDescriptor) -> tuple[RotationWakeKind, datetime, UUID | None, UUID | None]:
    """Returns a stable identity tuple for detecting a stuck wake that failed to advance."""
    return (
        wake.wake_kind,
        ensure_utc_datetime(wake.wake_at_utc),
        wake.rotation_id,
        wake.target_id,
    )


async def _invoke_optional_callback[T](
    *,
    callback: Callable[[T], Awaitable[object] | None] | None,
    payload: T,
    label: str,
) -> None:
    """Runs an optional sync or async callback while isolating non-cancellation errors."""
    if callback is None:
        return
    try:
        result = callback(payload)
        if inspect.isawaitable(result):
            await result
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Rotation v2 %s callback failed", label)


def _extract_failed_recovery_rotation_ids(
    recovery: RotationStartupRecoveryResult,
) -> tuple[frozenset[UUID], bool]:
    """Collects rotation IDs that failed startup recovery and flags any unscoped effect failures."""
    failed_ids: set[UUID] = set(recovery.failed_rotation_ids)
    failed_ids.update(recovery.unresolved_playtime_conflict_rotation_ids)
    has_unscoped_failure = False
    if recovery.effect_result is not None:
        for failure in recovery.effect_result.failures:
            effect = failure.effect
            if isinstance(effect, (StickyBoardEffect, SchedulerWakeEffect)):
                if effect.rotation_id is not None:
                    failed_ids.add(effect.rotation_id)
                else:
                    has_unscoped_failure = True
            else:
                has_unscoped_failure = True
    return frozenset(failed_ids), has_unscoped_failure


class RotationWakeScheduler:
    """Event-driven scheduler that sleeps until the earliest persisted rotation wake."""

    def __init__(
        self,
        *,
        membership_provider: MembershipSnapshotProvider | None = None,
        wait_until_ready_fn: WaitUntilReadyFn | None = None,
        is_client_initialized_fn: IsClientInitializedFn | None = None,
        sticky_store: StickyBoardStoreProtocol | None = None,
        dispatcher: RotationEffectDispatcher | None = None,
        uow_factory: RotationUnitOfWorkFactory | None = None,
        candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
        now_fn: Callable[[], datetime] | None = None,
        on_wake_dispatched: WakeDispatchCallback | None = None,
        on_startup_recovery: StartupRecoveryCallback | None = None,
        run_startup_recovery: bool = True,
        use_cache: bool = True,
        uninitialized_retry_seconds: float = DEFAULT_UNINITIALIZED_RETRY_SECONDS,
        initial_error_backoff_seconds: float = DEFAULT_INITIAL_ERROR_BACKOFF_SECONDS,
        max_error_backoff_seconds: float = DEFAULT_MAX_ERROR_BACKOFF_SECONDS,
        max_sleep_slice_seconds: float = DEFAULT_MAX_SLEEP_SLICE_SECONDS,
        max_no_change_streak: int = DEFAULT_MAX_NO_CHANGE_STREAK,
        max_startup_recovery_retries: int = DEFAULT_MAX_STARTUP_RECOVERY_RETRIES,
    ) -> None:
        validated_uninit = validate_positive_float(
            value=uninitialized_retry_seconds,
            name="uninitialized_retry_seconds",
        )
        validated_initial_backoff = validate_positive_float(
            value=initial_error_backoff_seconds,
            name="initial_error_backoff_seconds",
        )
        validated_max_backoff = validate_positive_float(
            value=max_error_backoff_seconds,
            name="max_error_backoff_seconds",
        )
        if validated_max_backoff < validated_initial_backoff:
            raise ValueError("max_error_backoff_seconds must be at least initial_error_backoff_seconds")
        validated_sleep_slice = validate_positive_float(
            value=max_sleep_slice_seconds,
            name="max_sleep_slice_seconds",
        )
        if not is_strict_int(max_no_change_streak) or max_no_change_streak < 1:
            raise ValueError("max_no_change_streak must be a positive integer")
        if not is_strict_int(max_startup_recovery_retries) or max_startup_recovery_retries < 0:
            raise ValueError("max_startup_recovery_retries must be a non-negative integer")

        self._membership_provider = membership_provider
        self._wait_until_ready_fn = wait_until_ready_fn
        self._is_client_initialized_fn = is_client_initialized_fn
        self._sticky_store = sticky_store
        self._dispatcher = dispatcher
        self._uow_factory = uow_factory
        self._candidate_loader = candidate_loader
        self._now_fn: Callable[[], datetime] = now_fn if now_fn is not None else resolve_utc_now
        self._on_wake_dispatched = on_wake_dispatched
        self._on_startup_recovery = on_startup_recovery
        self._run_startup_recovery = run_startup_recovery
        self._use_cache = use_cache
        self._uninitialized_retry_seconds = validated_uninit
        self._initial_error_backoff_seconds = validated_initial_backoff
        self._max_error_backoff_seconds = validated_max_backoff
        self._max_sleep_slice_seconds = validated_sleep_slice
        self._max_no_change_streak = max_no_change_streak
        self._max_startup_recovery_retries = max_startup_recovery_retries

        self._stop_event: asyncio.Event | None = None
        self._wake_event: asyncio.Event | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._closed: bool = False
        self._next_wake: NextWakeDescriptor | None = None
        self._next_wake_from_db: bool = False
        self._notified_wake: NextWakeDescriptor | None = None
        self._needs_db_sync: bool = True
        self._db_op_in_flight: bool = False
        self._invalidated_during_db_op: bool = False
        self._nudge_epoch: int = 0
        self._consecutive_errors: int = 0
        self._consecutive_no_change_due: int = 0

    def _compute_error_backoff(self) -> float:
        self._consecutive_errors += 1
        exponent = min(self._consecutive_errors - 1, 30)
        return min(self._max_error_backoff_seconds, self._initial_error_backoff_seconds * (2**exponent))

    def _apply_post_db_state(self, *, db_next: NextWakeDescriptor | None) -> bool:
        """Merges concurrent notifications captured during a DB read against `db_next`."""
        notified = self._notified_wake
        self._notified_wake = None
        invalidated = self._invalidated_during_db_op
        self._invalidated_during_db_op = False
        if notified is not None and _is_strictly_earlier(candidate=notified, current=db_next):
            self._next_wake = notified
            self._next_wake_from_db = False
        else:
            self._next_wake = db_next
            self._next_wake_from_db = db_next is not None
        self._needs_db_sync = invalidated
        return invalidated

    async def _sleep_until_stopped(self, *, seconds: float) -> None:
        if self._stop_event is None or self._stop_event.is_set() or seconds <= 0:
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)

    async def _sleep_wake_aware_backoff(self, *, seconds: float, since_epoch: int) -> None:
        if (
            self._stop_event is None
            or self._wake_event is None
            or self._stop_event.is_set()
            or self._nudge_epoch != since_epoch
            or seconds <= 0
        ):
            return
        self._wake_event.clear()
        if self._stop_event.is_set() or self._nudge_epoch != since_epoch:
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._wake_event.wait(), timeout=seconds)

    async def _run_startup_recovery_phase(self) -> bool:
        """Retries startup recovery with bounded backoff until it succeeds or shutdown starts."""
        stop_event = self._stop_event
        if stop_event is None:
            return False

        # Wait until the database client reports initialized before scanning running rotations.
        while (
            not stop_event.is_set()
            and self._is_client_initialized_fn is not None
            and not self._is_client_initialized_fn()
        ):
            await self._sleep_until_stopped(seconds=self._uninitialized_retry_seconds)
        if stop_event.is_set():
            return False

        pending_rotation_ids: frozenset[UUID] | None = None
        partial_retries_used = 0
        while not stop_event.is_set():
            token = _SUPPRESS_SELF_WAKE_SCHEDULER.set(self)
            try:
                if pending_rotation_ids is None:
                    recovery = await recover_running_rotations_on_startup(
                        now_utc=ensure_utc_datetime(self._now_fn()),
                        sticky_store=self._sticky_store,
                        dispatcher=self._dispatcher,
                        uow_factory=self._uow_factory,
                    )
                else:
                    recovery = await recover_running_rotations_on_startup(
                        now_utc=ensure_utc_datetime(self._now_fn()),
                        only_rotation_ids=pending_rotation_ids,
                        sticky_store=self._sticky_store,
                        dispatcher=self._dispatcher,
                        uow_factory=self._uow_factory,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Rotation v2 startup recovery failed; retrying with backoff")
                await self._sleep_until_stopped(seconds=self._compute_error_backoff())
                continue
            finally:
                _SUPPRESS_SELF_WAKE_SCHEDULER.reset(token)

            await _invoke_optional_callback(
                callback=self._on_startup_recovery,
                payload=recovery,
                label="startup-recovery",
            )
            if not recovery.has_failures:
                self._consecutive_errors = 0
                return True

            failed_ids, has_unscoped_failure = _extract_failed_recovery_rotation_ids(recovery)
            effect_failure_count = len(recovery.effect_result.failures) if recovery.effect_result is not None else 0
            if partial_retries_used < self._max_startup_recovery_retries:
                partial_retries_used += 1
                pending_rotation_ids = None if (has_unscoped_failure or not failed_ids) else failed_ids
                retry_scope = (
                    "all running rotations"
                    if pending_rotation_ids is None
                    else f"{len(pending_rotation_ids)} failed rotation(s)"
                )
                backoff_seconds = self._compute_error_backoff()
                logger.warning(
                    "Rotation v2 startup recovery completed with partial failures "
                    "(failed=%d, unresolved_conflicts=%d, effect_failures=%d); "
                    "retrying %s in %.1fs (attempt %d/%d)",
                    len(recovery.failed_rotation_ids),
                    len(recovery.unresolved_playtime_conflict_rotation_ids),
                    effect_failure_count,
                    retry_scope,
                    backoff_seconds,
                    partial_retries_used,
                    self._max_startup_recovery_retries,
                )
                await self._sleep_until_stopped(seconds=backoff_seconds)
                continue

            # Continue into the normal wake loop once bounded retries are exhausted so a
            # persistently failing rotation cannot starve healthy rotations indefinitely.
            logger.error(
                "Rotation v2 startup recovery exhausted %d partial retry attempt(s) "
                "(failed=%d, unresolved_conflicts=%d, effect_failures=%d); "
                "proceeding to wake loop",
                self._max_startup_recovery_retries,
                len(recovery.failed_rotation_ids),
                len(recovery.unresolved_playtime_conflict_rotation_ids),
                effect_failure_count,
            )
            self._consecutive_errors = 0
            return True

        return False

    async def _sync_from_db(self) -> bool:
        """Refreshes the next persisted wake from PostgreSQL while preserving concurrent nudges."""
        self._notified_wake = None
        self._invalidated_during_db_op = False
        self._db_op_in_flight = True
        try:
            db_next = await load_next_rotation_wake(
                as_of_utc=ensure_utc_datetime(self._now_fn()),
                uow_factory=self._uow_factory,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Failed to load next rotation v2 scheduler wake")
            self._needs_db_sync = True
            return False
        finally:
            self._db_op_in_flight = False

        self._apply_post_db_state(db_next=db_next)
        return True

    async def _run_dispatch_and_refresh(
        self,
        *,
        wake: NextWakeDescriptor,
        sweep_time: datetime,
    ) -> tuple[bool, bool]:
        """Dispatches one authoritative DB wake, refreshes the next wake, and flags backoff if stalled."""
        self._notified_wake = None
        self._invalidated_during_db_op = False
        self._db_op_in_flight = True
        # Suppress re-entrant notifications emitted by our own dispatch while allowing other tasks through.
        token = _SUPPRESS_SELF_WAKE_SCHEDULER.set(self)
        refresh_failed = False
        post_now: datetime | None = None
        db_next: NextWakeDescriptor | None = None
        try:
            # Phase 1: Dispatch the due wake. If dispatch itself fails, reschedule a DB sync right away.
            try:
                dispatch_result = await dispatch_due_wake(
                    wake=wake,
                    now_utc=sweep_time,
                    membership_provider=self._membership_provider,
                    dispatcher=self._dispatcher,
                    uow_factory=self._uow_factory,
                    candidate_loader=self._candidate_loader,
                    use_cache=self._use_cache,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Rotation v2 wake dispatch failed for kind=%s rotation_id=%s",
                    wake.wake_kind.value,
                    wake.rotation_id,
                )
                self._notified_wake = None
                self._invalidated_during_db_op = False
                self._needs_db_sync = True
                return False, False

            # Phase 2: Refresh the next wake separately so a transient read failure never drops the
            # callback for an already-committed dispatch result.
            try:
                post_now = ensure_utc_datetime(self._now_fn())
                db_next = await load_next_rotation_wake(
                    as_of_utc=post_now,
                    uow_factory=self._uow_factory,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Failed to refresh next rotation v2 scheduler wake after dispatch (kind=%s rotation_id=%s)",
                    wake.wake_kind.value,
                    wake.rotation_id,
                )
                refresh_failed = True
        finally:
            _SUPPRESS_SELF_WAKE_SCHEDULER.reset(token)
            self._db_op_in_flight = False

        if refresh_failed:
            self._notified_wake = None
            self._invalidated_during_db_op = False
            self._needs_db_sync = True
            invalidated = False
        else:
            invalidated = self._apply_post_db_state(db_next=db_next)

        # Deliver the callback even when Phase 2 failed so Discord actions are never lost.
        if dispatch_result.has_changes or dispatch_result.has_discord_actions:
            await _invoke_optional_callback(
                callback=self._on_wake_dispatched,
                payload=dispatch_result,
                label="wake-dispatched",
            )

        if dispatch_result.has_failures:
            logger.warning(
                "Rotation v2 wake dispatch reported failures/conflicts "
                "(kind=%s, failed=%d, unresolved_conflicts=%d, effect_failures=%d); backing off",
                wake.wake_kind.value,
                len(dispatch_result.failed_rotation_ids),
                len(dispatch_result.unresolved_playtime_conflict_rotation_ids),
                len(dispatch_result.effect_failures),
            )
            return not refresh_failed, True

        if refresh_failed:
            return False, False

        # Skip stall/no-change backoff when an external mutation invalidated the wake during dispatch
        # so the worker resyncs immediately against the updated DB state.
        if invalidated or self._needs_db_sync:
            self._consecutive_no_change_due = 0
            return True, False

        if db_next is not None and post_now is not None and ensure_utc_datetime(db_next.wake_at_utc) <= post_now:
            if _wake_identity_key(db_next) == _wake_identity_key(wake):
                logger.warning(
                    "Rotation v2 wake %s at %s did not advance after dispatch; backing off",
                    db_next.wake_kind.value,
                    ensure_utc_datetime(db_next.wake_at_utc).isoformat(),
                )
                return True, True
            if not dispatch_result.has_changes:
                self._consecutive_no_change_due += 1
                if self._consecutive_no_change_due >= self._max_no_change_streak:
                    logger.warning(
                        "Rotation v2 wake loop hit %d consecutive no-change due wakes; backing off",
                        self._consecutive_no_change_due,
                    )
                    return True, True
                return True, False

        self._consecutive_no_change_due = 0
        return True, False

    async def _worker_loop(self) -> None:
        """Waits for readiness, recovers running rotations, and sleeps until the next persisted wake."""
        stop_event = self._stop_event
        wake_event = self._wake_event
        if stop_event is None or wake_event is None:
            return

        # Phase 1: Wait until the caller signals guild/runtime caches are ready.
        if self._wait_until_ready_fn is not None:
            await self._wait_until_ready_fn()
            if stop_event.is_set():
                return

        # Phase 2: Reconcile missed playtime transitions and rehydrate sticky boards once before looping.
        if self._run_startup_recovery:
            recovered = await self._run_startup_recovery_phase()
            if not recovered or stop_event.is_set():
                return

        # Phase 3: Sleep cleanly with zero DB polling when idle or waiting for a future wake.
        while not stop_event.is_set():
            if self._is_client_initialized_fn is not None and not self._is_client_initialized_fn():
                self._needs_db_sync = True
                await self._sleep_until_stopped(seconds=self._uninitialized_retry_seconds)
                continue

            if self._needs_db_sync:
                nudge_epoch = self._nudge_epoch
                if not await self._sync_from_db():
                    await self._sleep_wake_aware_backoff(
                        seconds=self._compute_error_backoff(),
                        since_epoch=nudge_epoch,
                    )
                    continue
                self._consecutive_errors = 0

            target = self._next_wake
            if target is None:
                wake_event.clear()
                if stop_event.is_set():
                    break
                # Re-check state after clearing wake_event so a nudge right before wait() is never lost.
                if self._needs_db_sync or self._next_wake is not None:
                    continue
                await wake_event.wait()
                continue

            curr_time = ensure_utc_datetime(self._now_fn())
            remaining = (ensure_utc_datetime(target.wake_at_utc) - curr_time).total_seconds()
            if remaining > 0:
                wake_event.clear()
                if stop_event.is_set():
                    break
                if self._needs_db_sync or self._next_wake != target:
                    continue
                sleep_seconds = min(remaining, self._max_sleep_slice_seconds)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(wake_event.wait(), timeout=sleep_seconds)
                continue

            # Synthetic wake nudges carry no target_id; sync with DB first to dispatch the authoritative top wake.
            if not self._next_wake_from_db:
                self._needs_db_sync = True
                continue

            nudge_epoch = self._nudge_epoch
            ok, needs_backoff = await self._run_dispatch_and_refresh(wake=target, sweep_time=curr_time)
            if not ok:
                await self._sleep_wake_aware_backoff(
                    seconds=self._compute_error_backoff(),
                    since_epoch=nudge_epoch,
                )
                continue
            if needs_backoff:
                await self._sleep_wake_aware_backoff(
                    seconds=self._compute_error_backoff(),
                    since_epoch=nudge_epoch,
                )
                continue
            self._consecutive_errors = 0

    @property
    def is_running(self) -> bool:
        """Returns True when the background scheduler task is active."""
        return self._worker_task is not None and not self._worker_task.done()

    @property
    def next_wake(self) -> NextWakeDescriptor | None:
        """Returns the earliest currently scheduled wake descriptor, if any."""
        return self._next_wake

    def start(self) -> None:
        """Starts the background wake scheduler task on the active event loop."""
        if self._closed:
            raise RuntimeError("Cannot start a closed RotationWakeScheduler.")
        if self.is_running:
            return
        if self._worker_task is not None:
            if self._worker_task.done() and not self._worker_task.cancelled():
                previous_exc = self._worker_task.exception()
                if previous_exc is not None:
                    logger.warning(
                        "Previous rotation v2 wake scheduler task exited with error before restart",
                        exc_info=previous_exc,
                    )
            # Clear stale loop state from a prior worker run before spawning a replacement task.
            self._next_wake = None
            self._next_wake_from_db = False
            self._notified_wake = None
            self._needs_db_sync = True
            self._db_op_in_flight = False
            self._invalidated_during_db_op = False
            self._nudge_epoch = 0
            self._consecutive_errors = 0
            self._consecutive_no_change_due = 0

        loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._worker_task = loop.create_task(
            self._worker_loop(),
            name="grouchibot-rotation-v2-wake-scheduler",
        )

    def notify_wake(self, effect: SchedulerWakeEffect) -> None:
        """Advises the scheduler of an earlier wake timestamp (matches `SchedulerWakeEffectHandler`)."""
        if self._closed or _SUPPRESS_SELF_WAKE_SCHEDULER.get() is self:
            return
        candidate = NextWakeDescriptor(
            wake_kind=effect.wake_kind,
            wake_at_utc=ensure_utc_datetime(effect.wake_at_utc),
            rotation_id=effect.rotation_id,
            target_id=None,
        )
        # Only buffer nudges arriving while a DB read is in flight. Pre-read nudges are already
        # committed in PostgreSQL, so preserving them across a sync would resurrect cancelled wakes
        # after invalidate_wake().
        if self._db_op_in_flight:
            self._notified_wake = _earlier_wake(first=self._notified_wake, second=candidate)
        is_earlier = _is_strictly_earlier(candidate=candidate, current=self._next_wake)
        if is_earlier:
            self._next_wake = candidate
            self._next_wake_from_db = False
        if is_earlier or self._needs_db_sync:
            self._nudge_epoch += 1
            if self._wake_event is not None:
                self._wake_event.set()

    def invalidate_wake(self) -> None:
        """Forces a DB resync on the next loop turn when a cached wake may have been cancelled or moved."""
        if self._closed:
            return
        self._needs_db_sync = True
        if self._db_op_in_flight:
            self._invalidated_during_db_op = True
        self._nudge_epoch += 1
        if self._wake_event is not None:
            self._wake_event.set()

    async def aclose(self) -> None:
        """Stops the background scheduler task and waits for clean exit."""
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
        if worker_task is not None:
            if not worker_task.done():
                worker_task.cancel()
            try:
                await worker_task
            except asyncio.CancelledError:
                current_task = asyncio.current_task()
                if current_task is not None and current_task.cancelling() > 0:
                    raise
            except Exception:
                logger.warning("Rotation v2 wake scheduler exited with error during shutdown", exc_info=True)
