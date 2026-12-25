"""Event-driven background hook worker for rotation v2 eligibility, config, and departure updates."""

import asyncio
import contextlib
import inspect
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from data.common.validators import validate_positive_float, validate_positive_snowflake
from data.rotation_v2.protocols import RotationChannelCacheProtocol, RotationUnitOfWorkFactory
from services.rotation_v2.effects import RotationEffectDispatcher
from services.rotation_v2.eligibility import SchedulingCandidateLoaderProtocol
from services.rotation_v2.grid import resolve_utc_now
from services.rotation_v2.hooks.departures import (
    reconcile_departed_guild_members,
    reconcile_offline_departures,
)
from services.rotation_v2.hooks.server_config import reconcile_server_config_update
from services.rotation_v2.hooks.types import (
    CharacterWarmupFn,
    IsClientInitializedFn,
    MembershipSnapshotProvider,
    OfflineDepartureSummaryCallback,
    OfflineMembershipsProvider,
    ReconcileSummaryCallback,
    WaitUntilReadyFn,
)
from services.rotation_v2.hooks.user_updates import reconcile_user_update
from utils.validation import is_strict_int

logger = logging.getLogger(__name__)

DEFAULT_UNINITIALIZED_RETRY_SECONDS: Final[float] = 5.0
DEFAULT_RETRY_INITIAL_SECONDS: Final[float] = 5.0
DEFAULT_RETRY_MAX_SECONDS: Final[float] = 60.0
DEFAULT_MAX_RETRIES: Final[int] = 3


@dataclass(frozen=True, slots=True)
class _RetryState:
    due_at: float
    attempts_used: int


def _compute_backoff_seconds(*, attempt: int, initial_seconds: float, max_seconds: float) -> float:
    """Computes capped exponential backoff delay for 1-based retry attempt `attempt`."""
    return min(max_seconds, initial_seconds * (2 ** (attempt - 1)))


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


class RotationHookWorker:
    """Event-driven worker that coalesces departures, config edits, and user updates without idle polling."""

    def __init__(
        self,
        *,
        membership_provider: MembershipSnapshotProvider | None = None,
        offline_memberships_provider: OfflineMembershipsProvider | None = None,
        wait_until_ready_fn: WaitUntilReadyFn | None = None,
        is_client_initialized_fn: IsClientInitializedFn | None = None,
        channel_cache: RotationChannelCacheProtocol | None = None,
        dispatcher: RotationEffectDispatcher | None = None,
        uow_factory: RotationUnitOfWorkFactory | None = None,
        candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
        now_fn: Callable[[], datetime] | None = None,
        on_reconcile_summary: ReconcileSummaryCallback | None = None,
        on_offline_departure_summary: OfflineDepartureSummaryCallback | None = None,
        character_warmup_fn: CharacterWarmupFn | None = None,
        enable_classicrank_warmup: bool = True,
        use_cache: bool = True,
        uninitialized_retry_seconds: float = DEFAULT_UNINITIALIZED_RETRY_SECONDS,
        retry_initial_seconds: float = DEFAULT_RETRY_INITIAL_SECONDS,
        retry_max_seconds: float = DEFAULT_RETRY_MAX_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        self._membership_provider = membership_provider
        self._offline_memberships_provider = offline_memberships_provider
        self._wait_until_ready_fn = wait_until_ready_fn
        self._is_client_initialized_fn = is_client_initialized_fn
        self._channel_cache = channel_cache
        self._dispatcher = dispatcher
        self._uow_factory = uow_factory
        self._candidate_loader = candidate_loader
        self._now_fn: Callable[[], datetime] = now_fn if now_fn is not None else resolve_utc_now
        self._on_reconcile_summary = on_reconcile_summary
        self._on_offline_departure_summary = on_offline_departure_summary
        self._character_warmup_fn = character_warmup_fn
        self._enable_classicrank_warmup = enable_classicrank_warmup
        self._use_cache = use_cache
        self._uninitialized_retry_seconds = validate_positive_float(
            value=uninitialized_retry_seconds,
            name="uninitialized_retry_seconds",
        )
        self._retry_initial_seconds = validate_positive_float(
            value=retry_initial_seconds,
            name="retry_initial_seconds",
        )
        self._retry_max_seconds = validate_positive_float(
            value=retry_max_seconds,
            name="retry_max_seconds",
        )
        if self._retry_max_seconds < self._retry_initial_seconds:
            raise ValueError("retry_max_seconds must be at least retry_initial_seconds")
        if not is_strict_int(max_retries) or max_retries < 0:
            raise ValueError("max_retries must be a non-negative integer")
        self._max_retries = max_retries

        # Priority queues: departures -> server-config edits -> user updates.
        self._pending_departures: dict[int, set[int]] = {}
        self._pending_servers: set[int] = set()
        # Map user_id -> None (cross-server scan) or set[int] (server-scoped updates).
        self._pending_users: dict[int, set[int] | None] = {}

        # Bounded backoff retry queues (only active after transient reconciliation failures).
        self._offline_retry: _RetryState | None = None
        # None retries the full sweep; a set retries only the failed server IDs.
        self._offline_retry_server_ids: set[int] | None = None
        self._departure_retries: dict[int, tuple[set[int], _RetryState]] = {}
        self._server_retries: dict[int, _RetryState] = {}
        self._user_retries: dict[tuple[int, int | None], _RetryState] = {}

        self._stop_event: asyncio.Event | None = None
        self._wake_event: asyncio.Event | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._closed: bool = False

    def _has_immediate_work(self) -> bool:
        return bool(self._pending_departures or self._pending_servers or self._pending_users)

    def _next_retry_due_at(self) -> float | None:
        due_times: list[float] = []
        if self._offline_retry is not None:
            due_times.append(self._offline_retry.due_at)
        due_times.extend(state.due_at for _, state in self._departure_retries.values())
        due_times.extend(state.due_at for state in self._server_retries.values())
        due_times.extend(state.due_at for state in self._user_retries.values())
        return min(due_times) if due_times else None

    def _next_retry_state(self, *, previous_attempts: int, label: str) -> _RetryState | None:
        if previous_attempts >= self._max_retries:
            logger.error("Exhausted %d retries for rotation v2 %s; dropping work", self._max_retries, label)
            return None
        next_attempt = previous_attempts + 1
        delay = _compute_backoff_seconds(
            attempt=next_attempt,
            initial_seconds=self._retry_initial_seconds,
            max_seconds=self._retry_max_seconds,
        )
        due_at = asyncio.get_running_loop().time() + delay
        return _RetryState(due_at=due_at, attempts_used=next_attempt)

    def _is_user_scope_pending(self, *, user_id: int, server_id: int | None) -> bool:
        if user_id not in self._pending_users:
            return False
        pending_scope = self._pending_users[user_id]
        return pending_scope is None or (server_id is not None and server_id in pending_scope)

    def _schedule_offline_retry(
        self,
        *,
        target_server_ids: set[int] | None,
        previous_attempts: int,
    ) -> None:
        if self._closed:
            return
        next_state = self._next_retry_state(
            previous_attempts=previous_attempts,
            label="startup offline departures",
        )
        if next_state is None:
            return
        if target_server_ids is None or (self._offline_retry is not None and self._offline_retry_server_ids is None):
            self._offline_retry_server_ids = None
        else:
            merged = set(target_server_ids)
            if self._offline_retry_server_ids is not None:
                merged.update(self._offline_retry_server_ids)
            self._offline_retry_server_ids = merged
        self._offline_retry = next_state

    def _schedule_departure_retry(
        self,
        *,
        server_id: int,
        user_ids: tuple[int, ...],
        previous_attempts: int,
    ) -> None:
        if self._closed:
            return
        # If a fresh event arrived while this batch was running, merge failed users into it immediately.
        if server_id in self._pending_departures:
            self._pending_departures[server_id].update(user_ids)
            return
        existing = self._departure_retries.get(server_id)
        next_state = self._next_retry_state(
            previous_attempts=previous_attempts,
            label=f"member departures (server={server_id})",
        )
        if next_state is None:
            if existing is not None:
                existing[0].update(user_ids)
            return
        merged_ids = set(user_ids)
        if existing is not None:
            merged_ids.update(existing[0])
        self._departure_retries[server_id] = (merged_ids, next_state)

    def _schedule_server_retry(self, *, server_id: int, previous_attempts: int) -> None:
        if self._closed or server_id in self._pending_servers:
            return
        next_state = self._next_retry_state(
            previous_attempts=previous_attempts,
            label=f"server config (server={server_id})",
        )
        if next_state is not None:
            self._server_retries[server_id] = next_state

    def _schedule_user_retry(
        self,
        *,
        user_id: int,
        server_id: int | None,
        previous_attempts: int,
    ) -> None:
        if self._closed or self._is_user_scope_pending(user_id=user_id, server_id=server_id):
            return
        next_state = self._next_retry_state(
            previous_attempts=previous_attempts,
            label=f"user update (user={user_id}, server={server_id})",
        )
        if next_state is not None:
            self._user_retries[(user_id, server_id)] = next_state

    async def _run_next_due_retry(self, *, now: float) -> bool:
        """Runs the highest-priority retry whose backoff deadline has elapsed."""
        if self._offline_retry is not None and self._offline_retry.due_at <= now:
            retry_state = self._offline_retry
            target_server_ids = self._offline_retry_server_ids
            self._offline_retry = None
            self._offline_retry_server_ids = None
            await self._run_startup_offline_reconciliation(
                target_server_ids=target_server_ids,
                attempt_count=retry_state.attempts_used,
            )
            return True

        due_departures = sorted(sid for sid, (_, state) in self._departure_retries.items() if state.due_at <= now)
        if due_departures:
            server_id = due_departures[0]
            user_ids_set, retry_state = self._departure_retries.pop(server_id)
            await self._process_member_departures(
                server_id=server_id,
                user_ids=tuple(sorted(user_ids_set)),
                attempt_count=retry_state.attempts_used,
            )
            return True

        due_servers = sorted(sid for sid, state in self._server_retries.items() if state.due_at <= now)
        if due_servers:
            server_id = due_servers[0]
            retry_state = self._server_retries.pop(server_id)
            await self._process_server_config_update(
                server_id=server_id,
                attempt_count=retry_state.attempts_used,
            )
            return True

        due_users = [key for key, state in self._user_retries.items() if state.due_at <= now]
        if due_users:
            user_id, scoped_server_id = due_users[0]
            retry_state = self._user_retries.pop((user_id, scoped_server_id))
            await self._process_user_update(
                user_id=user_id,
                server_scope=None if scoped_server_id is None else {scoped_server_id},
                attempt_count=retry_state.attempts_used,
            )
            return True

        return False

    async def _sleep_until_stopped(self, *, seconds: float) -> None:
        """Sleeps up to `seconds`, waking early if shutdown is requested."""
        if self._stop_event is None or self._stop_event.is_set() or seconds <= 0:
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)

    async def _run_startup_offline_reconciliation(
        self,
        *,
        target_server_ids: set[int] | None = None,
        attempt_count: int = 0,
    ) -> None:
        """Runs startup offline-departure cleanup and schedules bounded retries for failed servers."""
        if self._offline_memberships_provider is None:
            return
        if self._is_client_initialized_fn is not None and not self._is_client_initialized_fn():
            return
        try:
            # Re-read the membership provider on retry so members who rejoined during backoff are not evicted.
            snapshots = self._offline_memberships_provider()
            if target_server_ids is not None:
                snapshots = tuple(snapshot for snapshot in snapshots if snapshot.server_id in target_server_ids)
                if not snapshots:
                    return
            summary = await reconcile_offline_departures(
                server_memberships=snapshots,
                now_utc=self._now_fn(),
                channel_cache=self._channel_cache,
                dispatcher=self._dispatcher,
                uow_factory=self._uow_factory,
                candidate_loader=self._candidate_loader,
                use_cache=self._use_cache,
            )
            if summary.reconcile_summary.has_changes or summary.guilds_checked > 0:
                await _invoke_optional_callback(
                    callback=self._on_offline_departure_summary,
                    payload=summary,
                    label="offline-departure-summary",
                )
            if summary.failed_server_ids:
                self._schedule_offline_retry(
                    target_server_ids=set(summary.failed_server_ids),
                    previous_attempts=attempt_count,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Rotation v2 startup offline-departure reconciliation failed")
            self._schedule_offline_retry(
                target_server_ids=target_server_ids,
                previous_attempts=attempt_count,
            )

    async def _process_member_departures(
        self,
        *,
        server_id: int,
        user_ids: tuple[int, ...],
        attempt_count: int = 0,
    ) -> None:
        """Reconciles a coalesced batch of departed members for one server with bounded retry."""
        try:
            membership = self._membership_provider(server_id) if self._membership_provider is not None else None
            summary = await reconcile_departed_guild_members(
                server_id=server_id,
                user_ids=user_ids,
                now_utc=self._now_fn(),
                membership=membership,
                channel_cache=self._channel_cache,
                dispatcher=self._dispatcher,
                uow_factory=self._uow_factory,
                candidate_loader=self._candidate_loader,
                use_cache=self._use_cache,
            )
            if summary.has_changes:
                await _invoke_optional_callback(
                    callback=self._on_reconcile_summary,
                    payload=summary,
                    label="reconcile-summary",
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Rotation v2 member departure hook failed for server %s", server_id)
            self._schedule_departure_retry(
                server_id=server_id,
                user_ids=user_ids,
                previous_attempts=attempt_count,
            )

    async def _process_server_config_update(
        self,
        *,
        server_id: int,
        attempt_count: int = 0,
    ) -> None:
        """Reconciles blocked-role configuration changes for one server with bounded retry."""
        try:
            membership = self._membership_provider(server_id) if self._membership_provider is not None else None
            summary = await reconcile_server_config_update(
                server_id=server_id,
                now_utc=self._now_fn(),
                membership=membership,
                channel_cache=self._channel_cache,
                dispatcher=self._dispatcher,
                uow_factory=self._uow_factory,
                candidate_loader=self._candidate_loader,
                use_cache=self._use_cache,
            )
            if summary.has_changes:
                await _invoke_optional_callback(
                    callback=self._on_reconcile_summary,
                    payload=summary,
                    label="reconcile-summary",
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Rotation v2 server-config hook failed for server %s", server_id)
            self._schedule_server_retry(server_id=server_id, previous_attempts=attempt_count)

    async def _process_user_update(
        self,
        *,
        user_id: int,
        server_scope: set[int] | None,
        attempt_count: int = 0,
    ) -> None:
        """Reconciles one queued user update globally or across each scoped server with bounded retry."""
        stop_event = self._stop_event
        target_server_ids: tuple[int | None, ...] = (None,) if server_scope is None else tuple(sorted(server_scope))
        for scoped_server_id in target_server_ids:
            if stop_event is not None and stop_event.is_set():
                return
            try:
                summary = await reconcile_user_update(
                    user_id=user_id,
                    server_id=scoped_server_id,
                    now_utc=self._now_fn(),
                    membership_provider=self._membership_provider,
                    channel_cache=self._channel_cache,
                    dispatcher=self._dispatcher,
                    uow_factory=self._uow_factory,
                    candidate_loader=self._candidate_loader,
                    character_warmup_fn=self._character_warmup_fn,
                    enable_classicrank_warmup=self._enable_classicrank_warmup,
                    use_cache=self._use_cache,
                )
                if summary.has_changes:
                    await _invoke_optional_callback(
                        callback=self._on_reconcile_summary,
                        payload=summary,
                        label="reconcile-summary",
                    )
                # Retry only failed servers isolated inside cross-server reconciliation.
                for failed_server_id in summary.failed_server_ids:
                    self._schedule_user_retry(
                        user_id=user_id,
                        server_id=failed_server_id,
                        previous_attempts=attempt_count,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                if scoped_server_id is None:
                    logger.exception("Rotation v2 user hook failed for user %s", user_id)
                else:
                    logger.exception(
                        "Rotation v2 user hook failed for user %s in server %s",
                        user_id,
                        scoped_server_id,
                    )
                self._schedule_user_retry(
                    user_id=user_id,
                    server_id=scoped_server_id,
                    previous_attempts=attempt_count,
                )

    async def _worker_loop(self) -> None:
        """Waits for readiness, runs startup departure cleanup, and drains coalesced hook queues."""
        stop_event = self._stop_event
        wake_event = self._wake_event
        if stop_event is None or wake_event is None:
            return

        # Phase 1: Wait until the caller signals guild caches are ready.
        if self._wait_until_ready_fn is not None:
            await self._wait_until_ready_fn()
            if stop_event.is_set():
                return

        # Phase 2: Wait for DB initialization if needed, then reconcile members who departed offline.
        if self._offline_memberships_provider is not None:
            while (
                not stop_event.is_set()
                and self._is_client_initialized_fn is not None
                and not self._is_client_initialized_fn()
            ):
                await self._sleep_until_stopped(seconds=self._uninitialized_retry_seconds)
            if stop_event.is_set():
                return
            await self._run_startup_offline_reconciliation()
            if stop_event.is_set():
                return

        # Phase 3: Sleep on wake_event while idle (zero DB polling), waking for new work or due retries.
        while not stop_event.is_set():
            if not self.has_pending_work:
                wake_event.clear()
                if stop_event.is_set():
                    break
                # Re-check queues after clearing wake_event so an enqueue before wait() is never lost.
                if self.has_pending_work:
                    continue
                await wake_event.wait()
                continue

            if self._is_client_initialized_fn is not None and not self._is_client_initialized_fn():
                await self._sleep_until_stopped(seconds=self._uninitialized_retry_seconds)
                continue

            # Pop before awaiting so concurrent updates arriving mid-flight re-enqueue cleanly.
            if self._pending_departures:
                server_id = min(self._pending_departures)
                user_ids = tuple(sorted(self._pending_departures.pop(server_id)))
                await self._process_member_departures(server_id=server_id, user_ids=user_ids)
                continue

            if self._pending_servers:
                server_id = min(self._pending_servers)
                self._pending_servers.discard(server_id)
                await self._process_server_config_update(server_id=server_id)
                continue

            if self._pending_users:
                user_id = next(iter(self._pending_users))
                server_scope = self._pending_users.pop(user_id)
                await self._process_user_update(user_id=user_id, server_scope=server_scope)
                continue

            now = asyncio.get_running_loop().time()
            if await self._run_next_due_retry(now=now):
                continue

            next_due = self._next_retry_due_at()
            if next_due is None:
                continue
            delay = max(0.0, next_due - now)
            wake_event.clear()
            if stop_event.is_set():
                break
            if self._has_immediate_work():
                continue
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(wake_event.wait(), timeout=delay)

    @property
    def is_running(self) -> bool:
        """Returns True when the background worker task is active."""
        return self._worker_task is not None and not self._worker_task.done()

    @property
    def has_pending_work(self) -> bool:
        """Returns True when any immediate update or scheduled backoff retry is waiting."""
        return self._has_immediate_work() or self._next_retry_due_at() is not None

    def start(self) -> None:
        """Starts the background rotation hook worker task on the active event loop."""
        if self._closed:
            raise RuntimeError("Cannot start a closed RotationHookWorker.")
        if self.is_running:
            return
        if self._worker_task is not None and self._worker_task.done() and not self._worker_task.cancelled():
            # Retrieve and log any exception from an earlier crashed run before replacing the task handle.
            previous_exc = self._worker_task.exception()
            if previous_exc is not None:
                logger.warning(
                    "Previous rotation v2 hook worker task exited with error before restart",
                    exc_info=previous_exc,
                )

        loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        if self.has_pending_work:
            self._wake_event.set()
        self._worker_task = loop.create_task(
            self._worker_loop(),
            name="grouchibot-rotation-v2-hook-worker",
        )

    def enqueue_member_departure(self, *, server_id: int, user_id: int) -> None:
        """Queues a departed guild member for batched server-scoped cleanup."""
        if self._closed:
            return
        validate_positive_snowflake(value=server_id, field_name="server_id")
        validate_positive_snowflake(value=user_id, field_name="user_id")
        pending = self._pending_departures.setdefault(server_id, set())
        retry_entry = self._departure_retries.pop(server_id, None)
        if retry_entry is not None:
            pending.update(retry_entry[0])
        pending.add(user_id)
        if self._wake_event is not None:
            self._wake_event.set()

    def enqueue_user_update(self, user_id: int, server_id: int | None = None) -> None:
        """Queues a user update for reconciliation, matching `UserUpdatedHook` positional signature."""
        if self._closed:
            return
        validate_positive_snowflake(value=user_id, field_name="user_id")
        if server_id is not None:
            validate_positive_snowflake(value=server_id, field_name="server_id")

        if user_id not in self._pending_users:
            self._pending_users[user_id] = None if server_id is None else {server_id}
        elif server_id is None:
            # Upgrade any queued server-scoped entry for this user to a full cross-server scan.
            self._pending_users[user_id] = None
        else:
            existing_scope = self._pending_users[user_id]
            if existing_scope is not None:
                existing_scope.add(server_id)

        if server_id is None:
            for key in [k for k in self._user_retries if k[0] == user_id]:
                self._user_retries.pop(key, None)
        else:
            self._user_retries.pop((user_id, server_id), None)

        if self._wake_event is not None:
            self._wake_event.set()

    def enqueue_server_config_update(self, server_id: int) -> None:
        """Queues a server blocked-role update, matching `ServerConfigUpdatedHook` positional signature."""
        if self._closed:
            return
        validate_positive_snowflake(value=server_id, field_name="server_id")
        self._server_retries.pop(server_id, None)
        self._pending_servers.add(server_id)
        if self._wake_event is not None:
            self._wake_event.set()

    async def aclose(self) -> None:
        """Stops the worker task, clears pending queues, and waits for clean exit."""
        if self._closed and self._worker_task is None:
            return
        # Step 1: Mark closed and drop queued work so has_pending_work reflects shutdown immediately.
        self._closed = True
        self._pending_departures.clear()
        self._pending_servers.clear()
        self._pending_users.clear()
        self._offline_retry = None
        self._offline_retry_server_ids = None
        self._departure_retries.clear()
        self._server_retries.clear()
        self._user_retries.clear()

        # Step 2: Signal the worker loop to exit any wait or retry sleep.
        stop_event = self._stop_event
        if stop_event is not None:
            stop_event.set()
        wake_event = self._wake_event
        if wake_event is not None:
            wake_event.set()

        # Step 3: Cancel if running and await even when done so early task crashes are retrieved and logged.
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
                logger.warning("Rotation v2 hook worker exited with error during shutdown", exc_info=True)
