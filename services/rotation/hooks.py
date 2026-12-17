"""Background rotation recomputation reconcilers, departure cleanup, and event-driven worker."""

import asyncio
import contextlib
import inspect
import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final
from uuid import UUID

import discord

from data.common.validators import ensure_utc_datetime, validate_positive_float, validate_positive_snowflake
from data.rotation.cache import peek_cached_server_channel_bindings
from data.rotation.constants import RotationStatus
from data.rotation.mutations.hooks import vacate_rotation_shifts_for_users
from data.rotation.mutations.roster import remove_rotation_member
from data.rotation.queries import (
    get_guild_rotation_roster_members,
    get_rotation_scheduled_holder_ids,
    get_running_rotations_for_server,
    get_user_rotations,
)
from data.rotation.types import UserRotationRef, VacatedRotationShift
from data.user_characters.models import UserCharacter
from data.user_characters.queries import get_first_user_characters
from data.user_settings.queries import get_user_settings
from services.classicrank.actions import is_snapshot_fresh
from services.classicrank.constants import CLASSICRANK_SNAPSHOT_TTL_SECONDS
from services.classicrank.snapshots import load_cached_classicrank_characters, lookup_cached_classicrank_record
from services.classicrank.warmup import warmup_classicrank_characters
from services.common import resolve_action_now, resolve_now
from services.context import GuildContext
from services.rotation.grid import ROTATION_RECOMPUTE_LEAD_MINUTES
from services.rotation.rotations import to_rotation_ctx
from services.rotation.scheduling import load_server_eligibility_state, recompute_running_rotation_locked
from services.rotation.types import (
    DEFAULT_ROTATION_LOCKS,
    OfflineDepartureReconcileSummary,
    RotationActionContext,
    RotationHookReconcileSummary,
    VacatedGapEvent,
    VacatedGapReason,
)
from utils.lock import KeyedAsyncLock
from utils.timezone import try_parse_zoneinfo

logger = logging.getLogger(__name__)

IMMEDIATE_GAP_LEAD: Final[timedelta] = timedelta(minutes=ROTATION_RECOMPUTE_LEAD_MINUTES)
CLASSICRANK_WARMUP_TTL: Final[timedelta] = timedelta(seconds=CLASSICRANK_SNAPSHOT_TTL_SECONDS)
DEFAULT_UNINITIALIZED_RETRY_SECONDS: Final[float] = 5.0
_MIN_UTC: Final[datetime] = datetime.min.replace(tzinfo=UTC)

type WaitUntilReadyFn = Callable[[], Awaitable[object]]
type IsClientInitializedFn = Callable[[], bool]
type VacatedGapsCallback = Callable[[tuple[VacatedGapEvent, ...]], Awaitable[object] | None]
type ScheduleChangedCallback = Callable[[tuple[UUID, ...]], Awaitable[object] | None]


@dataclass(frozen=True, slots=True)
class _DepartedReconcileDetail:
    """Internal result carrying both public summary data and exact locked mutation counts."""

    summary: RotationHookReconcileSummary
    cleaned_user_ids: frozenset[int]
    updated_rotation_ids: frozenset[UUID]


class RotationRecomputeWorker:
    """Event-driven background worker that coalesces user/config hooks and runs rotation recomputes."""

    def __init__(
        self,
        *,
        bot: discord.Client,
        wait_until_ready_fn: WaitUntilReadyFn | None = None,
        is_client_initialized_fn: IsClientInitializedFn | None = None,
        locks: KeyedAsyncLock[int] = DEFAULT_ROTATION_LOCKS,
        now_fn: Callable[[], datetime] | None = None,
        on_vacated_gaps: VacatedGapsCallback | None = None,
        on_schedule_changed: ScheduleChangedCallback | None = None,
        uninitialized_retry_seconds: float = DEFAULT_UNINITIALIZED_RETRY_SECONDS,
    ) -> None:
        self._bot = bot
        self._wait_until_ready_fn = wait_until_ready_fn
        self._is_client_initialized_fn = is_client_initialized_fn
        self._locks = locks
        self._now_fn: Callable[[], datetime] = now_fn if now_fn is not None else resolve_now
        self._on_vacated_gaps = on_vacated_gaps
        self._on_schedule_changed = on_schedule_changed
        self._uninitialized_retry_seconds = validate_positive_float(
            value=uninitialized_retry_seconds,
            name="uninitialized_retry_seconds",
        )

        # Map user_id -> None (global all-server scan) or set[int] (server-scoped updates).
        self._pending_users: dict[int, set[int] | None] = {}
        self._pending_servers: set[int] = set()

        self._stop_event: asyncio.Event | None = None
        self._wake_event: asyncio.Event | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._closed: bool = False

    async def _sleep_until_stopped(self, *, seconds: float) -> None:
        """Sleeps up to `seconds`, waking early if shutdown is requested."""
        if self._stop_event is None or self._stop_event.is_set() or seconds <= 0:
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)

    async def _run_startup_offline_reconciliation(self) -> None:
        """Runs one startup offline-departure sweep across chunked guilds when the DB client is ready."""
        if self._is_client_initialized_fn is not None and not self._is_client_initialized_fn():
            return
        try:
            await reconcile_offline_departures_for_bot(
                bot=self._bot,
                curr_time=self._now_fn(),
                locks=self._locks,
                on_vacated_gaps=self._on_vacated_gaps,
                on_schedule_changed=self._on_schedule_changed,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Startup offline-departure reconciliation failed")

    async def _process_server_config_update(self, *, server_id: int) -> None:
        """Reconciles blocked-role configuration changes for one server with exception isolation."""
        try:
            await reconcile_server_config_update(
                bot=self._bot,
                server_id=server_id,
                curr_time=self._now_fn(),
                locks=self._locks,
                on_vacated_gaps=self._on_vacated_gaps,
                on_schedule_changed=self._on_schedule_changed,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Rotation server-config hook reconciliation failed for server %s", server_id)

    async def _process_user_update(
        self,
        *,
        user_id: int,
        server_scope: set[int] | None,
    ) -> None:
        """Reconciles one queued user update globally or across each scoped server."""
        stop_event = self._stop_event
        target_server_ids: tuple[int | None, ...] = (None,) if server_scope is None else tuple(sorted(server_scope))
        for scoped_server_id in target_server_ids:
            if stop_event is not None and stop_event.is_set():
                return
            try:
                await reconcile_user_update_across_rotations(
                    bot=self._bot,
                    user_id=user_id,
                    server_id=scoped_server_id,
                    curr_time=self._now_fn(),
                    locks=self._locks,
                    on_vacated_gaps=self._on_vacated_gaps,
                    on_schedule_changed=self._on_schedule_changed,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                if scoped_server_id is None:
                    logger.exception("Rotation user hook reconciliation failed for user %s", user_id)
                else:
                    logger.exception(
                        "Rotation user hook reconciliation failed for user %s in server %s",
                        user_id,
                        scoped_server_id,
                    )

    async def _worker_loop(self) -> None:
        """Waits for bot readiness, runs startup departure cleanup, and drains coalesced hook queues."""
        stop_event = self._stop_event
        wake_event = self._wake_event
        if stop_event is None or wake_event is None:
            return

        # Phase 1: Wait until the Discord guild cache is ready before scanning guilds.
        if self._wait_until_ready_fn is not None:
            await self._wait_until_ready_fn()
            if stop_event.is_set():
                return

        # Phase 2: Reconcile members who left chunked guilds while the bot was offline.
        await self._run_startup_offline_reconciliation()
        if stop_event.is_set():
            return

        # Phase 3: Sleep on wake_event when idle (zero DB polling) and drain one queued item per step.
        while not stop_event.is_set():
            if not self._pending_servers and not self._pending_users:
                wake_event.clear()
                if stop_event.is_set():
                    break
                # Re-check queues after clearing wake_event so an enqueue before wait() is never lost.
                if self._pending_servers or self._pending_users:
                    continue
                await wake_event.wait()
                continue

            if self._is_client_initialized_fn is not None and not self._is_client_initialized_fn():
                await self._sleep_until_stopped(seconds=self._uninitialized_retry_seconds)
                continue

            # Prioritize server-config updates and pop before awaiting so concurrent updates re-enqueue cleanly.
            if self._pending_servers:
                server_id = min(self._pending_servers)
                self._pending_servers.discard(server_id)
                await self._process_server_config_update(server_id=server_id)
                continue

            user_id = next(iter(self._pending_users))
            server_scope = self._pending_users.pop(user_id)
            await self._process_user_update(user_id=user_id, server_scope=server_scope)

    @property
    def is_running(self) -> bool:
        """Returns True when the background worker task is active."""
        return self._worker_task is not None and not self._worker_task.done()

    @property
    def has_pending_work(self) -> bool:
        """Returns True when queued user or server-config updates are waiting to be drained."""
        return bool(self._pending_servers or self._pending_users)

    def start(self) -> None:
        """Starts the background rotation recompute worker task on the active event loop."""
        if self._closed:
            raise RuntimeError("Cannot start a closed RotationRecomputeWorker.")
        if self.is_running:
            return

        loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        if self._pending_servers or self._pending_users:
            self._wake_event.set()
        self._worker_task = loop.create_task(
            self._worker_loop(),
            name="grouchibot-rotation-recompute-worker",
        )

    def enqueue_user_update(self, user_id: int, server_id: int | None = None) -> None:
        """Queues a user update for background reconciliation, coalescing and upgrading scopes."""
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

        if self._wake_event is not None:
            self._wake_event.set()

    def enqueue_server_config_update(self, server_id: int) -> None:
        """Queues a server blocked-role configuration update for background reconciliation."""
        if self._closed:
            return
        validate_positive_snowflake(value=server_id, field_name="server_id")
        self._pending_servers.add(server_id)
        if self._wake_event is not None:
            self._wake_event.set()

    async def aclose(self) -> None:
        """Stops the background worker task, clears pending queues, and waits for clean exit."""
        if self._closed and self._worker_task is None:
            return
        # Step 1: Mark closed and drop queued work so has_pending_work reflects shutdown immediately.
        self._closed = True
        self._pending_users.clear()
        self._pending_servers.clear()

        # Step 2: Signal the worker loop to exit any wait or retry sleep.
        stop_event = self._stop_event
        if stop_event is not None:
            stop_event.set()
        wake_event = self._wake_event
        if wake_event is not None:
            wake_event.set()

        # Step 3: Cancel and await the running task, propagating outer cancellation if our own task is cancelling.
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
                logger.warning("Rotation recompute worker exited with error during shutdown", exc_info=True)


def _rotation_sort_key(*, started_at: datetime | None, rotation_id: UUID) -> tuple[bool, datetime, UUID]:
    """Builds the deterministic `(started_at ASC NULLS LAST, rotation_id ASC)` sort key."""
    if started_at is None:
        return (True, _MIN_UTC, rotation_id)
    return (False, ensure_utc_datetime(started_at), rotation_id)


def _collect_immediate_vacated_gaps(
    *,
    server_id: int,
    rotation_id: UUID,
    vacated_shifts: Sequence[VacatedRotationShift],
    now_utc: datetime,
    reason: VacatedGapReason,
) -> list[VacatedGapEvent]:
    """Extracts `VacatedGapEvent` records for active or imminent (`<= now + 15m`) vacated shifts."""
    immediate_cutoff = ensure_utc_datetime(now_utc) + IMMEDIATE_GAP_LEAD
    events: list[VacatedGapEvent] = []
    for shift in vacated_shifts:
        vacated_start_utc = ensure_utc_datetime(shift.vacated_start_utc)
        if vacated_start_utc <= immediate_cutoff:
            events.append(
                VacatedGapEvent(
                    server_id=server_id,
                    rotation_id=rotation_id,
                    slot_id=shift.slot_id,
                    user_id=shift.user_id,
                    vacated_start_utc=vacated_start_utc,
                    vacated_end_utc=ensure_utc_datetime(shift.vacated_end_utc),
                    was_active=shift.was_active,
                    reason=reason,
                    checkin_message_id=shift.checkin_message_id,
                )
            )
    return events


async def _invoke_optional_callback[T](
    *,
    callback: Callable[[T], Awaitable[object] | None] | None,
    payload: T,
    label: str,
) -> None:
    """Runs an optional sync or async callback with exception isolation."""
    if not payload or callback is None:
        return
    try:
        result = callback(payload)
        if inspect.isawaitable(result):
            await result
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Rotation %s callback failed", label)


async def _dispatch_reconcile_callbacks(
    *,
    changed_rotation_ids: tuple[UUID, ...],
    vacated_gaps: tuple[VacatedGapEvent, ...],
    on_vacated_gaps: VacatedGapsCallback | None,
    on_schedule_changed: ScheduleChangedCallback | None,
) -> None:
    """Invokes optional Phase 5 handoff callbacks outside per-server locks."""
    await _invoke_optional_callback(
        callback=on_vacated_gaps,
        payload=vacated_gaps,
        label="vacated-gaps",
    )
    await _invoke_optional_callback(
        callback=on_schedule_changed,
        payload=changed_rotation_ids,
        label="schedule-changed",
    )


async def _finalize_reconcile_summary(
    *,
    recomputed_rotation_ids: Sequence[UUID],
    changed_rotation_ids: Sequence[UUID],
    vacated_gaps: Sequence[VacatedGapEvent],
    on_vacated_gaps: VacatedGapsCallback | None,
    on_schedule_changed: ScheduleChangedCallback | None,
) -> RotationHookReconcileSummary:
    """Packages reconciliation outputs, dispatches Phase 5 callbacks, and returns the summary."""
    recomputed_tuple = tuple(recomputed_rotation_ids)
    changed_tuple = tuple(changed_rotation_ids)
    vacated_tuple = tuple(vacated_gaps)
    await _dispatch_reconcile_callbacks(
        changed_rotation_ids=changed_tuple,
        vacated_gaps=vacated_tuple,
        on_vacated_gaps=on_vacated_gaps,
        on_schedule_changed=on_schedule_changed,
    )
    return RotationHookReconcileSummary(
        recomputed_rotation_ids=recomputed_tuple,
        changed_rotation_ids=changed_tuple,
        vacated_gaps=vacated_tuple,
    )


async def _vacate_and_collect_immediate_gaps(
    *,
    server_id: int,
    rotation_id: UUID,
    user_ids: Sequence[int],
    now_utc: datetime,
    reason: VacatedGapReason,
) -> tuple[bool, list[VacatedGapEvent]]:
    """Vacates shifts for `user_ids` in `rotation_id` and extracts any immediate `<= 15m` gap events."""
    vacate_result = await vacate_rotation_shifts_for_users(
        rotation_id=rotation_id,
        server_id=server_id,
        user_ids=user_ids,
        curr_time=now_utc,
    )
    if vacate_result is None or not vacate_result.vacated_shifts:
        return False, []
    immediate_gaps = _collect_immediate_vacated_gaps(
        server_id=server_id,
        rotation_id=rotation_id,
        vacated_shifts=vacate_result.vacated_shifts,
        now_utc=now_utc,
        reason=reason,
    )
    return True, immediate_gaps


async def _warmup_user_first_character_if_needed(
    *,
    user_id: int,
    curr_time: datetime,
) -> UserCharacter | None:
    """Best-effort refreshes a roster member's oldest character ClassicRank snapshot outside locks."""
    first_chars = await get_first_user_characters(user_ids=(user_id,))
    first_char = first_chars.get(user_id)
    if first_char is None:
        return None

    cached_by_key = await load_cached_classicrank_characters(
        character_names=(first_char.name,),
        log_context=f"rotation user hook warmup for user {user_id}",
    )
    cached_record = lookup_cached_classicrank_record(
        records_by_key=cached_by_key,
        character_name=first_char.name,
    )
    if cached_record is not None and is_snapshot_fresh(
        fetched_at=cached_record.fetched_at,
        curr_time=curr_time,
        ttl=CLASSICRANK_WARMUP_TTL,
    ):
        return first_char

    # Refresh missing or expired snapshots outside scheduling locks; never block recompute on upstream issues.
    await warmup_classicrank_characters(
        character_names=(first_char.name,),
        curr_time=curr_time,
        log_context=f"rotation user hook user_id={user_id}, character={first_char.name!r}",
    )
    return first_char


async def _reconcile_departed_guild_members_detailed(
    *,
    ctx: GuildContext,
    user_ids: Iterable[int],
    curr_time: datetime | None = None,
) -> _DepartedReconcileDetail:
    """Removes departed guild members from guild rotations and returns both summary and locked counts."""
    target_user_ids = tuple(dict.fromkeys(user_ids))
    if not target_user_ids:
        return _DepartedReconcileDetail(
            summary=RotationHookReconcileSummary(),
            cleaned_user_ids=frozenset(),
            updated_rotation_ids=frozenset(),
        )

    rotation_ctx = to_rotation_ctx(ctx=ctx)
    now_utc = resolve_action_now(curr_time=curr_time, ctx=rotation_ctx)
    target_user_set = set(target_user_ids)

    recomputed_rotation_ids: list[UUID] = []
    changed_rotation_ids: list[UUID] = []
    vacated_gaps: list[VacatedGapEvent] = []
    cleaned_user_ids: set[int] = set()
    updated_rotation_ids: set[UUID] = set()

    # Phase 1: Acquire the per-server lock and discover all rotations referencing any departed user.
    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        rotation_meta: dict[UUID, tuple[RotationStatus, datetime | None]] = {}
        users_by_rotation: dict[UUID, set[int]] = {}

        if len(target_user_ids) == 1:
            # Single-user fast path (e.g. on_member_remove): 1 indexed query covers roster and shifts.
            single_uid = target_user_ids[0]
            refs = await get_user_rotations(
                user_id=single_uid,
                curr_time=now_utc,
                server_id=rotation_ctx.guild_id,
            )
            for ref in refs:
                rotation_meta[ref.rotation_id] = (ref.status, ref.started_at)
                users_by_rotation.setdefault(ref.rotation_id, set()).add(single_uid)
        else:
            # Batch path (startup offline reconciliation): load guild roster and running rotations concurrently.
            roster_entries, running_refs = await asyncio.gather(
                get_guild_rotation_roster_members(server_id=rotation_ctx.guild_id),
                get_running_rotations_for_server(server_id=rotation_ctx.guild_id),
            )
            for entry in roster_entries:
                rotation_meta[entry.rotation_id] = (entry.status, entry.started_at)
                if entry.user_id in target_user_set:
                    users_by_rotation.setdefault(entry.rotation_id, set()).add(entry.user_id)

            # Also inspect running rotations for departed non-roster shift holders (e.g. manual holders).
            for running_ref in running_refs:
                rotation_meta.setdefault(running_ref.rotation_id, (RotationStatus.RUNNING, running_ref.started_at))
                already_targeted = users_by_rotation.get(running_ref.rotation_id, set())
                if target_user_set.issubset(already_targeted):
                    continue
                holder_ids = await get_rotation_scheduled_holder_ids(
                    rotation_id=running_ref.rotation_id,
                    server_id=rotation_ctx.guild_id,
                    curr_time=now_utc,
                )
                if holder_ids:
                    for uid in holder_ids:
                        if uid in target_user_set:
                            users_by_rotation.setdefault(running_ref.rotation_id, set()).add(uid)

        if not users_by_rotation:
            return _DepartedReconcileDetail(
                summary=RotationHookReconcileSummary(),
                cleaned_user_ids=frozenset(),
                updated_rotation_ids=frozenset(),
            )

        # Phase 2: Remove departed members from each rotation in deterministic start order and recompute.
        ordered_rotation_ids = sorted(
            users_by_rotation.keys(),
            key=lambda rid: _rotation_sort_key(started_at=rotation_meta[rid][1], rotation_id=rid),
        )
        for rotation_id in ordered_rotation_ids:
            is_running = rotation_meta[rotation_id][0] is RotationStatus.RUNNING
            rotation_deleted = False
            had_vacated = False

            for uid in sorted(users_by_rotation[rotation_id]):
                remove_result = await remove_rotation_member(
                    rotation_id=rotation_id,
                    server_id=rotation_ctx.guild_id,
                    user_id=uid,
                    curr_time=now_utc,
                )
                if remove_result is None:
                    rotation_deleted = True
                    break
                is_running = remove_result.rotation.status is RotationStatus.RUNNING
                user_changed = bool(
                    remove_result.removed
                    or remove_result.priorities_deleted > 0
                    or remove_result.cleared_seed_slot_ids
                    or remove_result.vacated_shifts
                )
                if user_changed:
                    cleaned_user_ids.add(uid)
                    updated_rotation_ids.add(rotation_id)
                if remove_result.vacated_shifts:
                    had_vacated = True
                    if is_running:
                        vacated_gaps.extend(
                            _collect_immediate_vacated_gaps(
                                server_id=rotation_ctx.guild_id,
                                rotation_id=rotation_id,
                                vacated_shifts=remove_result.vacated_shifts,
                                now_utc=now_utc,
                                reason="departed",
                            )
                        )

            if not rotation_deleted and is_running:
                recomputed = await recompute_running_rotation_locked(
                    ctx=rotation_ctx,
                    rotation_id=rotation_id,
                    now_utc=now_utc,
                )
                if recomputed is not None:
                    recomputed_rotation_ids.append(rotation_id)
                    if had_vacated or recomputed.has_changes:
                        changed_rotation_ids.append(rotation_id)
                        updated_rotation_ids.add(rotation_id)

    return _DepartedReconcileDetail(
        summary=RotationHookReconcileSummary(
            recomputed_rotation_ids=tuple(recomputed_rotation_ids),
            changed_rotation_ids=tuple(changed_rotation_ids),
            vacated_gaps=tuple(vacated_gaps),
        ),
        cleaned_user_ids=frozenset(cleaned_user_ids),
        updated_rotation_ids=frozenset(updated_rotation_ids),
    )


async def reconcile_user_update_across_rotations(
    *,
    bot: discord.Client,
    user_id: int,
    server_id: int | None = None,
    curr_time: datetime | None = None,
    locks: KeyedAsyncLock[int] = DEFAULT_ROTATION_LOCKS,
    on_vacated_gaps: VacatedGapsCallback | None = None,
    on_schedule_changed: ScheduleChangedCallback | None = None,
) -> RotationHookReconcileSummary:
    """Reconciles a user's availability, eligibility, or restriction change across affected rotations."""
    now_utc = resolve_now(curr_time=curr_time)

    # Phase 1: Fast-exit when the user is neither on any rotation roster nor holding an active/future shift.
    refs = await get_user_rotations(
        user_id=user_id,
        curr_time=now_utc,
        server_id=server_id,
    )
    if not refs:
        return RotationHookReconcileSummary()

    # Phase 2: Warm the user's oldest character ClassicRank snapshot outside all per-server locks.
    running_refs = [ref for ref in refs if ref.status is RotationStatus.RUNNING]
    if any(ref.is_roster_member for ref in refs):
        first_char = await _warmup_user_first_character_if_needed(user_id=user_id, curr_time=now_utc)
    else:
        if not running_refs:
            return RotationHookReconcileSummary()
        first_chars = await get_first_user_characters(user_ids=(user_id,))
        first_char = first_chars.get(user_id)

    if not running_refs:
        return RotationHookReconcileSummary()

    # Phase 3: Check global required eligibility (valid timezone + at least one registered character).
    if first_char is None:
        has_required_eligibility = False
    else:
        user_settings = await get_user_settings(user_id=user_id, use_cache=False)
        has_required_eligibility = try_parse_zoneinfo(timezone=user_settings.timezone) is not None

    # Group running rotations by server_id so each server's rotations execute under one per-server lock.
    refs_by_server: dict[int, list[UserRotationRef]] = {}
    for ref in running_refs:
        refs_by_server.setdefault(ref.server_id, []).append(ref)

    recomputed_rotation_ids: list[UUID] = []
    changed_rotation_ids: list[UUID] = []
    vacated_gaps: list[VacatedGapEvent] = []
    isolate_server_errors = server_id is None and len(refs_by_server) > 1

    # Phase 4: Reconcile each affected server deterministically under its per-server lock.
    for target_server_id, server_refs in sorted(refs_by_server.items()):
        ordered_refs = sorted(
            server_refs,
            key=lambda ref: _rotation_sort_key(started_at=ref.started_at, rotation_id=ref.rotation_id),
        )
        try:
            async with locks.acquire(target_server_id):
                rotation_ctx = RotationActionContext(
                    guild_id=target_server_id,
                    guild=bot.get_guild(target_server_id),
                    bot=bot,
                    curr_time=now_utc,
                    locks=locks,
                )
                eligibility = await load_server_eligibility_state(ctx=rotation_ctx, now_utc=now_utc)
                restriction = eligibility.check_restriction(user_id=user_id)

                vacate_reason: VacatedGapReason | None
                if restriction == "departed":
                    vacate_reason = "departed"
                elif restriction == "restricted":
                    vacate_reason = "restricted"
                elif not has_required_eligibility:
                    vacate_reason = "ineligible"
                else:
                    vacate_reason = None

                for ref in ordered_refs:
                    had_vacated = False
                    # Only restricted, departed, or missing-timezone/character users vacate active/locked shifts.
                    if vacate_reason is not None:
                        had_vacated, gaps = await _vacate_and_collect_immediate_gaps(
                            server_id=target_server_id,
                            rotation_id=ref.rotation_id,
                            user_ids=(user_id,),
                            now_utc=now_utc,
                            reason=vacate_reason,
                        )
                        vacated_gaps.extend(gaps)

                    recomputed = await recompute_running_rotation_locked(
                        ctx=rotation_ctx,
                        rotation_id=ref.rotation_id,
                        now_utc=now_utc,
                        eligibility=eligibility,
                    )
                    if recomputed is not None:
                        recomputed_rotation_ids.append(ref.rotation_id)
                        if had_vacated or recomputed.has_changes:
                            changed_rotation_ids.append(ref.rotation_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            if not isolate_server_errors:
                raise
            logger.exception(
                "Rotation user hook reconciliation failed for user %s in server %s",
                user_id,
                target_server_id,
            )

    # Phase 5: Notify Phase 5 listeners outside locks and return summary.
    return await _finalize_reconcile_summary(
        recomputed_rotation_ids=recomputed_rotation_ids,
        changed_rotation_ids=changed_rotation_ids,
        vacated_gaps=vacated_gaps,
        on_vacated_gaps=on_vacated_gaps,
        on_schedule_changed=on_schedule_changed,
    )


async def reconcile_server_config_update(
    *,
    bot: discord.Client,
    server_id: int,
    curr_time: datetime | None = None,
    locks: KeyedAsyncLock[int] = DEFAULT_ROTATION_LOCKS,
    on_vacated_gaps: VacatedGapsCallback | None = None,
    on_schedule_changed: ScheduleChangedCallback | None = None,
) -> RotationHookReconcileSummary:
    """Vacates newly blocked-role shift holders and recomputes all running rotations in `server_id`."""
    now_utc = resolve_now(curr_time=curr_time)
    recomputed_rotation_ids: list[UUID] = []
    changed_rotation_ids: list[UUID] = []
    vacated_gaps: list[VacatedGapEvent] = []

    # Phase 1: Acquire the server lock, load running rotations, and evaluate current server restrictions.
    async with locks.acquire(server_id):
        running_refs = await get_running_rotations_for_server(server_id=server_id)
        if not running_refs:
            return RotationHookReconcileSummary()

        ordered_refs = sorted(
            running_refs,
            key=lambda ref: _rotation_sort_key(started_at=ref.started_at, rotation_id=ref.rotation_id),
        )
        rotation_ctx = RotationActionContext(
            guild_id=server_id,
            guild=bot.get_guild(server_id),
            bot=bot,
            curr_time=now_utc,
            locks=locks,
        )
        eligibility = await load_server_eligibility_state(ctx=rotation_ctx, now_utc=now_utc)

        # Phase 2: Vacate restricted shift holders and recompute each running rotation in start order.
        for ref in ordered_refs:
            holder_ids = await get_rotation_scheduled_holder_ids(
                rotation_id=ref.rotation_id,
                server_id=server_id,
                curr_time=now_utc,
            )
            if holder_ids is None:
                continue

            had_vacated = False
            restricted_ids = tuple(
                uid for uid in holder_ids if eligibility.check_restriction(user_id=uid) == "restricted"
            )
            if restricted_ids:
                had_vacated, gaps = await _vacate_and_collect_immediate_gaps(
                    server_id=server_id,
                    rotation_id=ref.rotation_id,
                    user_ids=restricted_ids,
                    now_utc=now_utc,
                    reason="restricted",
                )
                vacated_gaps.extend(gaps)

            recomputed = await recompute_running_rotation_locked(
                ctx=rotation_ctx,
                rotation_id=ref.rotation_id,
                now_utc=now_utc,
                eligibility=eligibility,
            )
            if recomputed is not None:
                recomputed_rotation_ids.append(ref.rotation_id)
                if had_vacated or recomputed.has_changes:
                    changed_rotation_ids.append(ref.rotation_id)

    # Phase 3: Dispatch Phase 5 callbacks outside the server lock.
    return await _finalize_reconcile_summary(
        recomputed_rotation_ids=recomputed_rotation_ids,
        changed_rotation_ids=changed_rotation_ids,
        vacated_gaps=vacated_gaps,
        on_vacated_gaps=on_vacated_gaps,
        on_schedule_changed=on_schedule_changed,
    )


async def reconcile_departed_guild_members(
    *,
    ctx: GuildContext,
    user_ids: Iterable[int],
    curr_time: datetime | None = None,
    on_vacated_gaps: VacatedGapsCallback | None = None,
    on_schedule_changed: ScheduleChangedCallback | None = None,
) -> RotationHookReconcileSummary:
    """Removes departed guild members from all guild rotations and recomputes affected running schedules."""
    detail = await _reconcile_departed_guild_members_detailed(
        ctx=ctx,
        user_ids=user_ids,
        curr_time=curr_time,
    )
    await _dispatch_reconcile_callbacks(
        changed_rotation_ids=detail.summary.changed_rotation_ids,
        vacated_gaps=detail.summary.vacated_gaps,
        on_vacated_gaps=on_vacated_gaps,
        on_schedule_changed=on_schedule_changed,
    )
    return detail.summary


async def reconcile_offline_departures_for_bot(
    *,
    bot: discord.Client,
    curr_time: datetime | None = None,
    locks: KeyedAsyncLock[int] = DEFAULT_ROTATION_LOCKS,
    on_vacated_gaps: VacatedGapsCallback | None = None,
    on_schedule_changed: ScheduleChangedCallback | None = None,
) -> OfflineDepartureReconcileSummary:
    """Reconciles roster members who left chunked guilds while the bot was offline."""
    now_utc = resolve_now(curr_time=curr_time)
    guilds_checked = 0
    departed_users_cleaned = 0
    rotations_updated = 0
    all_changed_ids: list[UUID] = []
    vacated_gaps: list[VacatedGapEvent] = []

    # Phase 1: Scan chunked guilds with potential rotations and clean up members absent from guild cache.
    for guild in bot.guilds:
        # Never remove members from unchunked guilds where guild.get_member may be incomplete.
        if getattr(guild, "chunked", False) is not True:
            continue

        cached_bindings = peek_cached_server_channel_bindings(server_id=guild.id)
        if cached_bindings is not None and not any(binding.is_rotation for binding in cached_bindings.values()):
            continue

        guilds_checked += 1
        try:
            roster_entries = await get_guild_rotation_roster_members(server_id=guild.id)
            departed_user_ids = tuple(
                uid for uid in dict.fromkeys(entry.user_id for entry in roster_entries) if guild.get_member(uid) is None
            )
            if not departed_user_ids:
                continue

            detail = await _reconcile_departed_guild_members_detailed(
                ctx=RotationActionContext(
                    guild_id=guild.id,
                    guild=guild,
                    bot=bot,
                    curr_time=now_utc,
                    locks=locks,
                ),
                user_ids=departed_user_ids,
                curr_time=now_utc,
            )
            departed_users_cleaned += len(detail.cleaned_user_ids)
            rotations_updated += len(detail.updated_rotation_ids)
            all_changed_ids.extend(detail.summary.changed_rotation_ids)
            vacated_gaps.extend(detail.summary.vacated_gaps)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Offline departure reconciliation failed for guild %s", guild.id)

    # Phase 2: Dispatch aggregated Phase 5 callbacks once after all guilds finish.
    vacated_tuple = tuple(vacated_gaps)
    await _dispatch_reconcile_callbacks(
        changed_rotation_ids=tuple(all_changed_ids),
        vacated_gaps=vacated_tuple,
        on_vacated_gaps=on_vacated_gaps,
        on_schedule_changed=on_schedule_changed,
    )
    return OfflineDepartureReconcileSummary(
        guilds_checked=guilds_checked,
        departed_users_cleaned=departed_users_cleaned,
        rotations_updated=rotations_updated,
        vacated_gaps=vacated_tuple,
    )
