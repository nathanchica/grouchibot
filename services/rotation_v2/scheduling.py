"""Async UoW orchestration for rotation v2 auto-scheduling, horizon replenishment, and fill ranking."""

import logging
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Final
from uuid import UUID

from data.common.validators import ensure_utc_datetime, validate_positive_snowflake
from data.rotation_v2.constants import (
    RotationBlockState,
    RotationStatus,
    RotationWakeKind,
)
from data.rotation_v2.errors import (
    RotationBlockConflictError,
    RotationExclusivityConflictKind,
    RotationNotFoundError,
)
from data.rotation_v2.grid import BLOCK_STEP, floor_30m, require_30m_grid
from data.rotation_v2.protocols import RotationUnitOfWork, RotationUnitOfWorkFactory
from data.rotation_v2.types import (
    RotationBlockRecord,
    RotationMemberRecord,
    RotationOptOutRecord,
    RotationRecord,
    RotationSlotRecord,
)
from data.rotation_v2.uow import run_uow_with_retry, run_uow_with_retry_outcome
from data.rotation_v2.validators import (
    GetBlocksInput,
    GetRotationInput,
    GetSchedulingSnapshotInput,
    SetRotationHorizonInput,
    UpsertBlocksInput,
)
from services.rotation_v2.common import merge_sticky_board_effect
from services.rotation_v2.constants import (
    CHECKIN_LEAD_MINUTES,
    FILL_PING_BATCH_SIZE,
    MAX_SHIFT_SPAN,
    PLAYTIME_FAIRNESS_WINDOW_DAYS,
    SCHEDULE_HORIZON_MIN_HOURS,
)
from services.rotation_v2.effects import (
    NonChannelPostCommitEffect,
    RotationEffectDispatcher,
    SchedulerWakeEffect,
    StickyBoardEffect,
)
from services.rotation_v2.eligibility import (
    LoadedSchedulingCandidates,
    SchedulingCandidateLoaderProtocol,
    ServerMembershipSnapshot,
    load_scheduling_candidates,
    validate_membership_server,
)
from services.rotation_v2.engine import (
    EngineCandidateSpec,
    FillPingBatch,
    FillRankingRequest,
    RankedFillCandidate,
    SchedulingRequest,
    compute_rotation_schedule,
    engine_slots_from_snapshot,
    external_busy_blocks_from_records,
    rank_fill_candidates,
    select_next_fill_ping_batch,
)
from services.rotation_v2.grid import (
    build_claimable_gaps,
    compute_auto_schedule_start_utc,
    compute_lookback_start_utc,
    compute_target_horizon_end_utc,
    index_opt_out_blocks_by_user,
    is_horizon_replenish_due,
    resolve_utc_now,
)
from services.rotation_v2.sticky import ClaimableGapDescriptor
from utils.validation import is_strict_int

logger = logging.getLogger(__name__)

_MAX_SERVER_USER_CONFLICT_RETRIES: Final[int] = 2
_FAIRNESS_WINDOW_DELTA: Final[timedelta] = timedelta(days=PLAYTIME_FAIRNESS_WINDOW_DAYS)
_CHECKIN_LEAD_DELTA: Final[timedelta] = timedelta(minutes=CHECKIN_LEAD_MINUTES)
_HORIZON_REPLENISH_DELTA: Final[timedelta] = timedelta(hours=SCHEDULE_HORIZON_MIN_HOURS)


@dataclass(frozen=True, slots=True)
class RotationPreloadInputs:
    """Unlocked preload metadata consumed by `load_preloaded_candidates` outside DB locks."""

    rotation_id: UUID
    read_now: datetime
    preload_start: datetime
    preload_availability_end: datetime
    members: tuple[RotationMemberRecord, ...]
    roster_loaded: bool


@dataclass(frozen=True, slots=True)
class PreloadedRotationCandidates:
    """Preloaded candidate pool bound to the rotation ID read during preload."""

    rotation_id: UUID
    candidates: LoadedSchedulingCandidates


@dataclass(frozen=True, slots=True)
class ScheduleFillResult:
    """Summary of one scheduling pass over a running rotation's open blocks."""

    rotation: RotationRecord
    written_blocks: tuple[RotationBlockRecord, ...]
    open_blocks: tuple[tuple[UUID, datetime], ...]
    horizon_end_utc: datetime
    horizon_extended: bool = False
    effects: tuple[NonChannelPostCommitEffect, ...] = ()

    @property
    def assigned_count(self) -> int:
        """Returns the number of newly persisted auto-scheduled blocks."""
        return len(self.written_blocks)


@dataclass(frozen=True, slots=True)
class FillCandidateRankingResult:
    """Ranked candidates and next ping batch computed for a slot gap target block."""

    rotation: RotationRecord
    slot: RotationSlotRecord
    target_block_utc: datetime
    ranked_candidates: tuple[RankedFillCandidate, ...]
    batch: FillPingBatch


def _validate_locked_rotation(
    *,
    locked_rotation: RotationRecord,
    server_id: int,
    rotation_id: UUID,
) -> None:
    if locked_rotation.server_id != server_id or locked_rotation.id != rotation_id:
        raise ValueError(
            f"locked_rotation ({locked_rotation.server_id}, {locked_rotation.id}) "
            f"does not match ({server_id}, {rotation_id})"
        )


def _reconcile_candidates_with_snapshot(
    *,
    loaded: LoadedSchedulingCandidates,
    members: Sequence[RotationMemberRecord],
    opt_outs: Sequence[RotationOptOutRecord],
) -> tuple[EngineCandidateSpec, ...]:
    """Filters preloaded candidates to current members and applies authoritative snapshot opt-outs."""
    members_by_id = {member.user_id: member for member in members}
    opt_out_blocks_by_user = index_opt_out_blocks_by_user(opt_outs=opt_outs)

    reconciled: list[EngineCandidateSpec] = []
    for candidate in loaded.candidates:
        member = members_by_id.get(candidate.user_id)
        if member is None:
            continue
        reconciled.append(
            replace(
                candidate,
                joined_at=member.joined_at,
                sort_order=member.sort_order,
                opt_out_blocks=opt_out_blocks_by_user.get(candidate.user_id, frozenset()),
            )
        )
    return tuple(reconciled)


async def _resolve_candidates_for_snapshot(
    *,
    loaded_candidates: LoadedSchedulingCandidates | None,
    loader: SchedulingCandidateLoaderProtocol,
    server_id: int,
    members: Sequence[RotationMemberRecord],
    opt_outs: Sequence[RotationOptOutRecord],
    window_start_utc: datetime,
    availability_end_utc: datetime,
    now_utc: datetime,
    membership: ServerMembershipSnapshot | None,
    use_cache: bool,
) -> tuple[LoadedSchedulingCandidates, tuple[EngineCandidateSpec, ...]]:
    """Loads, window-checks, and reconciles preloaded candidates in-memory against snapshot state."""
    # Short-circuit empty rosters so callers never invoke candidate loaders inside a locked transaction.
    if not members:
        return (
            LoadedSchedulingCandidates(
                candidates=(),
                eligibility_by_user={},
                ineligible_user_ids=frozenset(),
                window_start_utc=window_start_utc,
                availability_end_utc=availability_end_utc,
            ),
            (),
        )

    if loaded_candidates is None or not loaded_candidates.covers_window(
        window_start_utc=window_start_utc,
        availability_end_utc=availability_end_utc,
    ):
        fresh = await loader(
            server_id=server_id,
            members=members,
            opt_outs=opt_outs,
            window_start_utc=window_start_utc,
            availability_end_utc=availability_end_utc,
            now_utc=now_utc,
            membership=membership,
            use_cache=use_cache,
        )
        return fresh, fresh.candidates

    # Reconcile preloaded candidates strictly in-memory against snapshot members and opt-outs.
    # Members who join between the unlocked preload and the locked snapshot are intentionally
    # not backfilled inside the FOR UPDATE transaction; they linearize after lock release and
    # are picked up by the join flow's own scheduling pass.
    reconciled = _reconcile_candidates_with_snapshot(
        loaded=loaded_candidates,
        members=members,
        opt_outs=opt_outs,
    )
    return loaded_candidates, reconciled


def _has_changed_imminent_open_gap(
    *,
    slot_ids: Sequence[UUID],
    written_blocks: Sequence[RotationBlockRecord],
    existing_blocks: Sequence[RotationBlockRecord],
    previous_horizon_utc: datetime | None,
    horizon_end_utc: datetime,
    horizon_extended: bool,
    now_utc: datetime,
) -> bool:
    """Returns True when new blocks or a horizon extension alter any active or imminent OPEN gap."""
    if not written_blocks and not horizon_extended:
        return False
    now = ensure_utc_datetime(now_utc)
    new_horizon = ensure_utc_datetime(horizon_end_utc)
    current_block = floor_30m(ts=now)
    scan_end = min(compute_auto_schedule_start_utc(now_utc=now), new_horizon)
    if scan_end <= current_block:
        return False

    existing_by_slot: dict[UUID, set[datetime]] = {}
    for block in existing_blocks:
        existing_by_slot.setdefault(block.slot_id, set()).add(ensure_utc_datetime(block.block_start_utc))

    written_by_slot: dict[UUID, set[datetime]] = {}
    for block in written_blocks:
        written_by_slot.setdefault(block.slot_id, set()).add(ensure_utc_datetime(block.block_start_utc))

    # When horizon grew, check every configured slot so extended or newly exposed OPEN spans refresh the board.
    target_slot_ids: Sequence[UUID] = slot_ids if horizon_extended else tuple(written_by_slot)
    if not target_slot_ids:
        return False

    prev_horizon = ensure_utc_datetime(previous_horizon_utc) if previous_horizon_utc is not None else None

    for slot_id in target_slot_ids:
        existing_ticks = existing_by_slot.get(slot_id, set())
        written_ticks = written_by_slot.get(slot_id, set())

        # Step 1: Check whether any newly written block filled or truncated an active/imminent OPEN span.
        if written_ticks:
            earliest_written = min(written_ticks)
            if current_block <= earliest_written < scan_end:
                return True
            cursor = earliest_written - BLOCK_STEP
            while cursor >= current_block:
                if cursor in existing_ticks:
                    break
                if cursor < scan_end:
                    return True
                cursor -= BLOCK_STEP

        # Step 2: Check whether extending the horizon lengthened or newly exposed an active/imminent OPEN span.
        if not horizon_extended:
            continue
        cursor = current_block
        while cursor < scan_end:
            if cursor in existing_ticks or cursor in written_ticks:
                cursor += BLOCK_STEP
                continue
            # A previously unset or expired horizon means this active/imminent OPEN span is newly visible.
            if prev_horizon is None or cursor >= prev_horizon:
                return True
            # Compare where this open span stops before vs. after extension (ignoring blocks already handled above).
            pre_end = min((ts for ts in existing_ticks if ts >= cursor), default=prev_horizon)
            pre_end = min(pre_end, prev_horizon)
            post_end = min((ts for ts in existing_ticks | written_ticks if ts >= cursor), default=new_horizon)
            post_end = min(post_end, new_horizon)
            if post_end != pre_end:
                return True
            cursor += BLOCK_STEP

    return False


def _resolve_horizon_window(
    *,
    current_horizon: datetime | None,
    now_utc: datetime,
    extend_horizon: bool,
) -> tuple[datetime, bool]:
    """Computes the target horizon end and whether it advances past `current_horizon`."""
    default_horizon = compute_target_horizon_end_utc(now_utc=now_utc)
    if current_horizon is None:
        return default_horizon, True
    normalized_current = ensure_utc_datetime(current_horizon)
    needs_extend = extend_horizon or is_horizon_replenish_due(
        horizon_end_utc=normalized_current,
        now_utc=now_utc,
    )
    if needs_extend and default_horizon > normalized_current:
        return default_horizon, True
    return normalized_current, False


def _resolve_schedule_window(
    *,
    current_horizon: datetime | None,
    now_utc: datetime,
    extend_horizon: bool,
    min_schedule_start_utc: datetime | None,
) -> tuple[datetime, datetime, bool]:
    """Computes `(schedule_start, effective_horizon, horizon_extended)` shared by preload and write paths.

    When the horizon advances, `schedule_start` is clamped down so the newly exposed slice
    `[max(auto_start, previous_horizon), effective_horizon)` is scheduled before persisting
    the advanced `horizon_end_utc`.
    """
    auto_start = compute_auto_schedule_start_utc(now_utc=now_utc)
    schedule_start = max(auto_start, min_schedule_start_utc) if min_schedule_start_utc is not None else auto_start
    effective_horizon, horizon_extended = _resolve_horizon_window(
        current_horizon=current_horizon,
        now_utc=now_utc,
        extend_horizon=extend_horizon,
    )
    if horizon_extended:
        # Clamp down so extending the horizon never skips scheduling the newly opened tail.
        extension_start = (
            max(auto_start, ensure_utc_datetime(current_horizon)) if current_horizon is not None else auto_start
        )
        schedule_start = min(schedule_start, extension_start)
    return schedule_start, effective_horizon, horizon_extended


def _validate_preload_args(
    *,
    server_id: int,
    membership: ServerMembershipSnapshot | None,
    now_utc: datetime | None,
    min_schedule_start_utc: datetime | None,
) -> tuple[datetime | None, datetime | None]:
    """Validates common preload arguments upfront before opening any DB transaction."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    validate_membership_server(server_id=server_id, membership=membership)
    explicit_now = ensure_utc_datetime(now_utc) if now_utc is not None else None
    validated_min_start = (
        require_30m_grid(value=min_schedule_start_utc, field_name="min_schedule_start_utc")
        if min_schedule_start_utc is not None
        else None
    )
    return explicit_now, validated_min_start


async def _run_standalone_schedule_fill(
    *,
    server_id: int,
    rotation_id: UUID,
    now_utc: datetime | None,
    extend_horizon: bool,
    only_when_replenish_due: bool,
    min_schedule_start_utc: datetime | None,
    membership: ServerMembershipSnapshot | None,
    dispatcher: RotationEffectDispatcher | None,
    uow_factory: RotationUnitOfWorkFactory | None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None,
    use_cache: bool,
    operation_name: str,
) -> ScheduleFillResult | None:
    """Runs a standalone scheduling pass outside the channel-cache lock with unlocked candidate preloading.

    On the normal path candidate loading completes before acquiring the FOR UPDATE row lock;
    only a mid-flight clock boundary that widens the required window triggers a fallback reload.
    """
    # Validate caller inputs upfront before opening transactions or checking status/freshness.
    explicit_now, validated_min_start = _validate_preload_args(
        server_id=server_id,
        membership=membership,
        now_utc=now_utc,
        min_schedule_start_utc=min_schedule_start_utc,
    )
    loader = candidate_loader if candidate_loader is not None else load_scheduling_candidates

    # Phase 1: Read rotation state and roster in a short unlocked transaction so candidate
    # loading runs before acquiring the FOR UPDATE lock on the normal path.
    # Opt-outs are omitted here because Phase 3 always overwrites them from the locked snapshot.
    async def _preload_inputs(uow: RotationUnitOfWork) -> RotationPreloadInputs | None:
        read_now = explicit_now if explicit_now is not None else resolve_utc_now()
        rotation = await uow.rotations.get(GetRotationInput(server_id=server_id, rotation_id=rotation_id))
        if rotation is None:
            return None
        return await read_preload_inputs_in_uow(
            uow=uow,
            server_id=server_id,
            rotation=rotation,
            read_now=read_now,
            extend_horizon=extend_horizon,
            only_when_replenish_due=only_when_replenish_due,
            min_schedule_start_utc=validated_min_start,
            skip_when_no_slots=True,
        )

    preload_data = await run_uow_with_retry(
        _preload_inputs,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name=f"{operation_name}.preload",
    )
    if preload_data is None:
        return None

    # Phase 2: Load and project candidate availability with zero UoW locks or DB connections held.
    preloaded = await load_preloaded_candidates(
        server_id=server_id,
        preload_inputs=preload_data,
        membership=membership,
        candidate_loader=loader,
        use_cache=use_cache,
    )
    preloaded_candidates = preloaded.candidates if preloaded is not None else None

    # Phase 3: Execute the locked write transaction directly via UoW (skipping the channel-cache
    # lock because scheduling passes only emit async wake/sticky effects and never touch bindings).
    async def _write_operation(uow: RotationUnitOfWork) -> ScheduleFillResult | None:
        write_now = explicit_now if explicit_now is not None else resolve_utc_now()
        locked = await uow.rotations.lock_for_update(server_id=server_id, rotation_id=rotation_id)
        if locked is None or locked.status is not RotationStatus.RUNNING:
            return None
        if only_when_replenish_due and not is_horizon_replenish_due(
            horizon_end_utc=locked.horizon_end_utc,
            now_utc=write_now,
        ):
            return None

        result = await fill_open_blocks_in_uow(
            uow=uow,
            server_id=server_id,
            rotation_id=rotation_id,
            now_utc=write_now,
            extend_horizon=extend_horizon,
            min_schedule_start_utc=validated_min_start,
            locked_rotation=locked,
            membership=membership,
            candidate_loader=loader,
            preloaded_candidates=preloaded_candidates,
            use_cache=use_cache,
        )
        if result is None:
            return None
        if result.written_blocks or result.horizon_extended:
            await uow.commit()
        return result

    outcome = await run_uow_with_retry_outcome(
        _write_operation,
        uow_factory=uow_factory,
        operation_name=operation_name,
    )
    result = outcome.value
    if result is not None and outcome.committed and result.effects and dispatcher is not None:
        await dispatcher.dispatch(result.effects, include_channel_effects=False)
    return result


def compute_schedule_wake_effects(
    *,
    rotation_id: UUID,
    written_blocks: Sequence[RotationBlockRecord],
    existing_blocks: Sequence[RotationBlockRecord],
    horizon_end_utc: datetime,
    horizon_extended: bool,
    now_utc: datetime,
) -> tuple[SchedulerWakeEffect, ...]:
    """Derives scheduler wake nudges for newly written auto blocks and horizon extensions."""
    now = ensure_utc_datetime(now_utc)
    horizon_end = require_30m_grid(value=horizon_end_utc, field_name="horizon_end_utc")
    current_block = floor_30m(ts=now)

    # Overlay written blocks onto existing blocks so predecessor lookups see the post-write timeline.
    combined: dict[tuple[UUID, datetime], RotationBlockRecord] = {
        (block.slot_id, require_30m_grid(value=block.block_start_utc, field_name="block_start_utc")): block
        for block in existing_blocks
    }
    normalized_written: list[tuple[datetime, RotationBlockRecord]] = []
    for block in written_blocks:
        block_start = require_30m_grid(value=block.block_start_utc, field_name="block_start_utc")
        combined[(block.slot_id, block_start)] = block
        normalized_written.append((block_start, block))

    earliest_checkin_start: datetime | None = None
    earliest_continuation_start: datetime | None = None

    for block_start, block in normalized_written:
        if block.state is not RotationBlockState.UNCONFIRMED:
            continue
        # Skip past blocks to match `wakes.py` so stale rows never emit check-in or continuation wakes.
        if block_start < current_block:
            continue
        prev_start = block_start - BLOCK_STEP
        prev = combined.get((block.slot_id, prev_start))
        has_valid_prev = (
            prev is not None
            and prev.user_id == block.user_id
            and prev_start >= current_block
            and not block.starts_new_stint
        )
        if not has_valid_prev:
            if earliest_checkin_start is None or block_start < earliest_checkin_start:
                earliest_checkin_start = block_start
        elif (
            prev is not None
            and prev.state is not RotationBlockState.UNCONFIRMED
            and (earliest_continuation_start is None or block_start < earliest_continuation_start)
        ):
            # Seamless CONFIRMED -> UNCONFIRMED continuation skips check-in and wakes at the boundary instead.
            earliest_continuation_start = block_start

    effects: list[SchedulerWakeEffect] = []
    if earliest_checkin_start is not None:
        effects.append(
            SchedulerWakeEffect(
                wake_kind=RotationWakeKind.CHECKIN_DUE,
                wake_at_utc=earliest_checkin_start - _CHECKIN_LEAD_DELTA,
                rotation_id=rotation_id,
            )
        )
    if earliest_continuation_start is not None:
        effects.append(
            SchedulerWakeEffect(
                wake_kind=RotationWakeKind.PLAYTIME_BOUNDARY,
                wake_at_utc=earliest_continuation_start,
                rotation_id=rotation_id,
            )
        )
    if horizon_extended:
        effects.append(
            SchedulerWakeEffect(
                wake_kind=RotationWakeKind.HORIZON_REPLENISH,
                wake_at_utc=horizon_end - _HORIZON_REPLENISH_DELTA,
                rotation_id=rotation_id,
            )
        )

    effects.sort(key=lambda effect: (effect.wake_at_utc, effect.wake_kind.value))
    return tuple(effects)


async def fill_open_blocks_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    rotation_id: UUID,
    now_utc: datetime,
    extend_horizon: bool = False,
    min_schedule_start_utc: datetime | None = None,
    locked_rotation: RotationRecord | None = None,
    membership: ServerMembershipSnapshot | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    preloaded_candidates: LoadedSchedulingCandidates | None = None,
    use_cache: bool = True,
) -> ScheduleFillResult | None:
    """Runs the auto-scheduler inside an active UoW transaction without committing it.

    When `preloaded_candidates` covers the scheduling window, reconciliation only filters out
    removed members and refreshes opt-outs in memory; it does not backfill members added after
    preload. Callers performing join/member-add flows should include the new user(s) in any
    preloaded candidate set or pass `preloaded_candidates=None`.
    """
    validate_positive_snowflake(value=server_id, field_name="server_id")
    validate_membership_server(server_id=server_id, membership=membership)
    now = ensure_utc_datetime(now_utc)
    if locked_rotation is not None:
        _validate_locked_rotation(locked_rotation=locked_rotation, server_id=server_id, rotation_id=rotation_id)
    min_start = (
        require_30m_grid(value=min_schedule_start_utc, field_name="min_schedule_start_utc")
        if min_schedule_start_utc is not None
        else None
    )

    # Always hold a row lock on the rotation before upsert_blocks (ON CONFLICT DO UPDATE)
    # so concurrent claims or manual assignments cannot be overwritten.
    rotation = (
        locked_rotation
        if locked_rotation is not None
        else await uow.rotations.lock_for_update(server_id=server_id, rotation_id=rotation_id)
    )
    if rotation is None or rotation.status is not RotationStatus.RUNNING:
        return None

    schedule_start, effective_horizon, horizon_extended = _resolve_schedule_window(
        current_horizon=rotation.horizon_end_utc,
        now_utc=now,
        extend_horizon=extend_horizon,
        min_schedule_start_utc=min_start,
    )

    # Short-circuit without loading scheduling snapshots when the window is already past the horizon.
    # Because `_resolve_schedule_window` clamps `schedule_start` down whenever the horizon extends,
    # `horizon_extended` is always False on this path.
    if schedule_start >= effective_horizon:
        return ScheduleFillResult(
            rotation=rotation,
            written_blocks=(),
            open_blocks=(),
            horizon_end_utc=effective_horizon,
            horizon_extended=False,
            effects=(),
        )

    loader = candidate_loader if candidate_loader is not None else load_scheduling_candidates
    lookback_start = compute_lookback_start_utc(now_utc=now)
    history_start = now - _FAIRNESS_WINDOW_DELTA
    # Extend availability projection and snapshot reads 18h past the horizon so consecutive
    # availability tie-breakers and following-stint checks see opt-outs and other rotations.
    availability_end = effective_horizon + MAX_SHIFT_SPAN

    loaded_candidates: LoadedSchedulingCandidates | None = preloaded_candidates
    snapshot_slot_ids: tuple[UUID, ...] = ()
    existing_blocks: tuple[RotationBlockRecord, ...] = ()
    written_blocks: tuple[RotationBlockRecord, ...] = ()
    open_blocks: tuple[tuple[UUID, datetime], ...] = ()

    for attempt in range(_MAX_SERVER_USER_CONFLICT_RETRIES + 1):
        snapshot = await uow.schedule.get_scheduling_snapshot(
            GetSchedulingSnapshotInput(
                rotation_id=rotation_id,
                server_id=server_id,
                window_start_utc=lookback_start,
                window_end_utc=availability_end,
                history_start_utc=history_start,
                as_of_utc=now,
            )
        )
        if snapshot.rotation.status is not RotationStatus.RUNNING:
            return None

        snapshot_slot_ids = tuple(slot.id for slot in snapshot.slots)
        existing_blocks = snapshot.rotation_blocks
        if not snapshot.slots:
            written_blocks = ()
            open_blocks = ()
            break

        loaded_candidates, solver_candidates = await _resolve_candidates_for_snapshot(
            loaded_candidates=loaded_candidates,
            loader=loader,
            server_id=server_id,
            members=snapshot.members,
            opt_outs=snapshot.opt_outs,
            window_start_utc=schedule_start,
            availability_end_utc=availability_end,
            now_utc=now,
            membership=membership,
            use_cache=use_cache,
        )

        plan = compute_rotation_schedule(
            request=SchedulingRequest(
                now_utc=now,
                schedule_start_utc=schedule_start,
                horizon_end_utc=effective_horizon,
                slots=engine_slots_from_snapshot(teams=snapshot.teams, slots=snapshot.slots),
                candidates=solver_candidates,
                rotation_blocks=snapshot.rotation_blocks,
                other_running_server_blocks=external_busy_blocks_from_records(
                    blocks=snapshot.other_running_server_blocks
                ),
                rolling_7d_playtime_seconds=dict(snapshot.rolling_7d_playtime_seconds),
            )
        )
        open_blocks = plan.open_blocks
        if not plan.has_assignments:
            written_blocks = ()
            break

        try:
            written_blocks = await uow.schedule.upsert_blocks(
                UpsertBlocksInput(
                    rotation_id=rotation_id,
                    server_id=server_id,
                    blocks=plan.to_block_writes(),
                    curr_time=now,
                )
            )
            break
        except RotationBlockConflictError as err:
            # Another rotation in this server may have booked the same player concurrently;
            # reload the snapshot and retry while reusing the already-projected candidate pool.
            if (
                err.conflict_kind is not RotationExclusivityConflictKind.SERVER_USER
                or attempt >= _MAX_SERVER_USER_CONFLICT_RETRIES
            ):
                raise
            logger.warning(
                "Retrying rotation v2 auto-schedule for rotation %s in server %s "
                "after server_user conflict (attempt %d)",
                rotation_id,
                server_id,
                attempt + 1,
            )

    updated_rotation = rotation
    if horizon_extended:
        updated_rotation = await uow.rotations.set_horizon_end_utc(
            SetRotationHorizonInput(
                rotation_id=rotation_id,
                server_id=server_id,
                horizon_end_utc=effective_horizon,
                curr_time=now,
            )
        )

    wake_effects = compute_schedule_wake_effects(
        rotation_id=rotation_id,
        written_blocks=written_blocks,
        existing_blocks=existing_blocks,
        horizon_end_utc=effective_horizon,
        horizon_extended=horizon_extended,
        now_utc=now,
    )
    effects: list[NonChannelPostCommitEffect] = list(wake_effects)
    if _has_changed_imminent_open_gap(
        slot_ids=snapshot_slot_ids,
        written_blocks=written_blocks,
        existing_blocks=existing_blocks,
        previous_horizon_utc=rotation.horizon_end_utc,
        horizon_end_utc=effective_horizon,
        horizon_extended=horizon_extended,
        now_utc=now,
    ):
        effects.append(
            StickyBoardEffect(
                server_id=updated_rotation.server_id,
                channel_id=updated_rotation.channel_id,
                rotation_id=updated_rotation.id,
            )
        )
    return ScheduleFillResult(
        rotation=updated_rotation,
        written_blocks=written_blocks,
        open_blocks=open_blocks,
        horizon_end_utc=effective_horizon,
        horizon_extended=horizon_extended,
        effects=tuple(effects),
    )


async def reschedule_running_rotation_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    locked_rotation: RotationRecord,
    now_utc: datetime,
    preloaded: PreloadedRotationCandidates | None = None,
    membership: ServerMembershipSnapshot | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> tuple[RotationRecord, ScheduleFillResult | None, tuple[NonChannelPostCommitEffect, ...]]:
    """Reschedules a locked running rotation using `preloaded` only if its ID matches, and merges sticky refresh."""
    # Discard preloaded candidates if an alias/channel move changed the target rotation ID.
    scoped_preload = (
        preloaded.candidates if preloaded is not None and preloaded.rotation_id == locked_rotation.id else None
    )
    fill_result = await fill_open_blocks_in_uow(
        uow=uow,
        server_id=server_id,
        rotation_id=locked_rotation.id,
        now_utc=now_utc,
        locked_rotation=locked_rotation,
        membership=membership,
        candidate_loader=candidate_loader,
        preloaded_candidates=scoped_preload,
        use_cache=use_cache,
    )
    updated_rotation = fill_result.rotation if fill_result is not None else locked_rotation
    effects: tuple[NonChannelPostCommitEffect, ...] = fill_result.effects if fill_result is not None else ()
    effects = merge_sticky_board_effect(effects=effects, rotation=updated_rotation)
    return updated_rotation, fill_result, effects


async def read_preload_inputs_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    rotation: RotationRecord,
    read_now: datetime,
    extend_horizon: bool = False,
    only_when_replenish_due: bool = False,
    min_schedule_start_utc: datetime | None = None,
    skip_when_no_slots: bool = False,
) -> RotationPreloadInputs | None:
    """Reads the target preload window and roster inside an unlocked UoW for a running rotation."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    normalized_now = ensure_utc_datetime(read_now)
    validated_min_start = (
        require_30m_grid(value=min_schedule_start_utc, field_name="min_schedule_start_utc")
        if min_schedule_start_utc is not None
        else None
    )
    if rotation.server_id != server_id:
        raise ValueError(f"rotation ({rotation.server_id}, {rotation.id}) does not match server_id ({server_id})")
    if rotation.status is not RotationStatus.RUNNING:
        return None
    if only_when_replenish_due and not is_horizon_replenish_due(
        horizon_end_utc=rotation.horizon_end_utc,
        now_utc=normalized_now,
    ):
        return None

    schedule_start, effective_horizon, _ = _resolve_schedule_window(
        current_horizon=rotation.horizon_end_utc,
        now_utc=normalized_now,
        extend_horizon=extend_horizon,
        min_schedule_start_utc=validated_min_start,
    )
    preload_availability_end = effective_horizon + MAX_SHIFT_SPAN
    if schedule_start >= effective_horizon:
        return RotationPreloadInputs(
            rotation_id=rotation.id,
            read_now=normalized_now,
            preload_start=schedule_start,
            preload_availability_end=preload_availability_end,
            members=(),
            roster_loaded=False,
        )

    if skip_when_no_slots:
        slot_count = await uow.structure.count_slots(rotation_id=rotation.id)
        if slot_count < 1:
            return RotationPreloadInputs(
                rotation_id=rotation.id,
                read_now=normalized_now,
                preload_start=schedule_start,
                preload_availability_end=preload_availability_end,
                members=(),
                roster_loaded=False,
            )

    members = await uow.roster.list_all_members(rotation_id=rotation.id)
    return RotationPreloadInputs(
        rotation_id=rotation.id,
        read_now=normalized_now,
        preload_start=schedule_start,
        preload_availability_end=preload_availability_end,
        members=members,
        roster_loaded=True,
    )


async def load_preloaded_candidates(
    *,
    server_id: int,
    preload_inputs: RotationPreloadInputs | None,
    membership: ServerMembershipSnapshot | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> PreloadedRotationCandidates | None:
    """Projects candidate availability outside any DB transaction using `preload_inputs`."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    validate_membership_server(server_id=server_id, membership=membership)
    if preload_inputs is None:
        return None
    loader = candidate_loader if candidate_loader is not None else load_scheduling_candidates
    if preload_inputs.members:
        loaded = await loader(
            server_id=server_id,
            members=preload_inputs.members,
            opt_outs=(),
            window_start_utc=preload_inputs.preload_start,
            availability_end_utc=preload_inputs.preload_availability_end,
            now_utc=preload_inputs.read_now,
            membership=membership,
            use_cache=use_cache,
        )
        return PreloadedRotationCandidates(
            rotation_id=preload_inputs.rotation_id,
            candidates=loaded,
        )
    if preload_inputs.roster_loaded:
        # Preserve an empty window-bounded preload when Phase 1 confirmed zero members so a
        # 0 -> 1 concurrent join reconciles to no candidates in-memory instead of calling loader
        # inside the FOR UPDATE lock. Cases where the roster was not read (no slots or window
        # past horizon) intentionally stay None.
        return PreloadedRotationCandidates(
            rotation_id=preload_inputs.rotation_id,
            candidates=LoadedSchedulingCandidates(
                candidates=(),
                eligibility_by_user={},
                ineligible_user_ids=frozenset(),
                window_start_utc=preload_inputs.preload_start,
                availability_end_utc=preload_inputs.preload_availability_end,
            ),
        )
    return None


async def fill_open_blocks_for_rotation(
    *,
    server_id: int,
    rotation_id: UUID,
    now_utc: datetime | None = None,
    extend_horizon: bool = False,
    min_schedule_start_utc: datetime | None = None,
    membership: ServerMembershipSnapshot | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> ScheduleFillResult | None:
    """Locks, fills open future blocks, commits when changed, and dispatches wake effects."""
    return await _run_standalone_schedule_fill(
        server_id=server_id,
        rotation_id=rotation_id,
        now_utc=now_utc,
        extend_horizon=extend_horizon,
        only_when_replenish_due=False,
        min_schedule_start_utc=min_schedule_start_utc,
        membership=membership,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        candidate_loader=candidate_loader,
        use_cache=use_cache,
        operation_name="rotation_v2.fill_open_blocks",
    )


async def replenish_rotation_horizon(
    *,
    server_id: int,
    rotation_id: UUID,
    now_utc: datetime | None = None,
    force: bool = False,
    membership: ServerMembershipSnapshot | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> ScheduleFillResult | None:
    """Extends a running rotation's schedule back to 24h when 18h or less remains."""
    return await _run_standalone_schedule_fill(
        server_id=server_id,
        rotation_id=rotation_id,
        now_utc=now_utc,
        extend_horizon=True,
        only_when_replenish_due=not force,
        min_schedule_start_utc=None,
        membership=membership,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        candidate_loader=candidate_loader,
        use_cache=use_cache,
        operation_name="rotation_v2.replenish_horizon",
    )


async def rank_fill_candidates_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    rotation_id: UUID,
    slot_id: UUID,
    target_block_utc: datetime,
    now_utc: datetime,
    holder_user_id: int | None = None,
    excluded_user_ids: Collection[int] = (),
    already_pinged_user_ids: Collection[int] = (),
    batch_size: int = FILL_PING_BATCH_SIZE,
    membership: ServerMembershipSnapshot | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    preloaded_candidates: LoadedSchedulingCandidates | None = None,
    use_cache: bool = True,
) -> FillCandidateRankingResult | None:
    """Loads rotation state, ranks eligible fill candidates, and returns the next ping batch.

    Locked/transactional callers should pass `preloaded_candidates` loaded outside the UoW
    transaction so `load_scheduling_candidates` does not open nested pool reads while holding locks.
    When `preloaded_candidates` covers the required window, reconciliation only filters out
    removed members and refreshes opt-outs in memory; it does not backfill members added after
    preload.
    """
    validate_positive_snowflake(value=server_id, field_name="server_id")
    validate_membership_server(server_id=server_id, membership=membership)
    if holder_user_id is not None:
        validate_positive_snowflake(value=holder_user_id, field_name="holder_user_id")
    frozen_excluded = frozenset(excluded_user_ids)
    for uid in frozen_excluded:
        validate_positive_snowflake(value=uid, field_name="excluded_user_id")
    frozen_pinged = frozenset(already_pinged_user_ids)
    for uid in frozen_pinged:
        validate_positive_snowflake(value=uid, field_name="already_pinged_user_id")
    if not is_strict_int(batch_size) or batch_size < 1:
        raise ValueError("batch_size must be a positive integer")
    now = ensure_utc_datetime(now_utc)
    target_block = require_30m_grid(value=target_block_utc, field_name="target_block_utc")
    if target_block + BLOCK_STEP <= now:
        raise ValueError("target_block_utc must not have already ended")

    window_start = floor_30m(ts=now)
    availability_end = target_block + MAX_SHIFT_SPAN
    try:
        snapshot = await uow.schedule.get_scheduling_snapshot(
            GetSchedulingSnapshotInput(
                rotation_id=rotation_id,
                server_id=server_id,
                window_start_utc=window_start,
                window_end_utc=availability_end,
                history_start_utc=now - _FAIRNESS_WINDOW_DELTA,
                as_of_utc=now,
            )
        )
    except RotationNotFoundError:
        return None
    if snapshot.rotation.status is not RotationStatus.RUNNING:
        return None

    target_slot = next((slot for slot in snapshot.slots if slot.id == slot_id), None)
    if target_slot is None:
        return None

    loader = candidate_loader if candidate_loader is not None else load_scheduling_candidates
    _, solver_candidates = await _resolve_candidates_for_snapshot(
        loaded_candidates=preloaded_candidates,
        loader=loader,
        server_id=server_id,
        members=snapshot.members,
        opt_outs=snapshot.opt_outs,
        window_start_utc=target_block,
        availability_end_utc=availability_end,
        now_utc=now,
        membership=membership,
        use_cache=use_cache,
    )
    engine_slots = engine_slots_from_snapshot(teams=snapshot.teams, slots=(target_slot,))
    ranked = rank_fill_candidates(
        request=FillRankingRequest(
            now_utc=now,
            target_block_utc=target_block,
            slot=engine_slots[0],
            candidates=solver_candidates,
            rotation_blocks=snapshot.rotation_blocks,
            other_running_server_blocks=external_busy_blocks_from_records(blocks=snapshot.other_running_server_blocks),
            rolling_7d_playtime_seconds=dict(snapshot.rolling_7d_playtime_seconds),
            holder_user_id=holder_user_id,
            excluded_user_ids=frozen_excluded,
        )
    )
    batch = select_next_fill_ping_batch(
        ranked=ranked,
        already_pinged_user_ids=frozen_pinged,
        batch_size=batch_size,
    )
    return FillCandidateRankingResult(
        rotation=snapshot.rotation,
        slot=target_slot,
        target_block_utc=target_block,
        ranked_candidates=ranked,
        batch=batch,
    )


async def compute_sticky_claimable_gaps_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    rotation_id: UUID,
    now_utc: datetime,
    locked_rotation: RotationRecord | None = None,
) -> tuple[ClaimableGapDescriptor, ...]:
    """Loads active/imminent rotation state and returns ordered sticky claim board gap descriptors."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    now = ensure_utc_datetime(now_utc)
    if locked_rotation is not None:
        _validate_locked_rotation(locked_rotation=locked_rotation, server_id=server_id, rotation_id=rotation_id)

    rotation = (
        locked_rotation
        if locked_rotation is not None
        else await uow.rotations.get(GetRotationInput(server_id=server_id, rotation_id=rotation_id))
    )
    if rotation is None or rotation.status is not RotationStatus.RUNNING or rotation.horizon_end_utc is None:
        return ()

    current_block = floor_30m(ts=now)
    horizon_end = ensure_utc_datetime(rotation.horizon_end_utc)
    if horizon_end <= current_block:
        return ()

    teams = await uow.structure.list_teams(server_id=server_id, rotation_id=rotation_id)
    if not teams:
        return ()
    slots = await uow.structure.list_slots(server_id=server_id, rotation_id=rotation_id)
    if not slots:
        return ()
    blocks = await uow.schedule.get_blocks(
        GetBlocksInput(
            rotation_id=rotation_id,
            server_id=server_id,
            start_utc=current_block,
            end_utc=horizon_end,
        )
    )
    active_fills = await uow.fills.list_active_for_rotation(rotation_id=rotation_id)
    return build_claimable_gaps(
        teams=teams,
        slots=slots,
        blocks=blocks,
        active_fill_requests=active_fills,
        horizon_end_utc=horizon_end,
        now_utc=now,
    )
