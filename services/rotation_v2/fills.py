"""Fill request ranking, opening, and wake helpers for rotation v2."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final
from uuid import UUID

from data.common.validators import ensure_utc_datetime, validate_positive_snowflake
from data.rotation_v2.constants import (
    RotationBlockState,
    RotationFillReason,
    RotationFillStatus,
    RotationStatus,
    RotationWakeKind,
)
from data.rotation_v2.errors import RotationNotFoundError
from data.rotation_v2.grid import BLOCK_STEP, floor_30m, require_30m_grid
from data.rotation_v2.protocols import RotationUnitOfWork
from data.rotation_v2.types import (
    RotationFillRequestRecord,
    RotationRecord,
    RotationSlotRecord,
)
from data.rotation_v2.validators import (
    CloseFillRequestInput,
    CreateFillRequestInput,
    GetBlocksInput,
    GetSchedulingSnapshotInput,
    UpdateFillRequestProgressInput,
)
from services.rotation_v2.constants import (
    FILL_PING_BATCH_SIZE,
    FILL_PING_INTERVAL_MINUTES,
    MAX_SHIFT_SPAN,
    PLAYTIME_FAIRNESS_WINDOW_DAYS,
)
from services.rotation_v2.effects import (
    NonChannelPostCommitEffect,
    SchedulerWakeEffect,
    StickyBoardEffect,
    merge_post_commit_effects,
    sort_wake_effects,
)
from services.rotation_v2.eligibility import (
    LoadedSchedulingCandidates,
    SchedulingCandidateLoaderProtocol,
    ServerMembershipSnapshot,
    load_scheduling_candidates,
    validate_membership_server,
)
from services.rotation_v2.engine import (
    FillPingBatch,
    FillRankingRequest,
    RankedFillCandidate,
    engine_slots_from_snapshot,
    external_busy_blocks_from_records,
    rank_fill_candidates,
    select_next_fill_ping_batch,
)
from services.rotation_v2.grid import (
    BlockGapSpan,
    compute_auto_schedule_start_utc,
    compute_open_block_gaps,
    order_slots_with_teams,
    resolve_fill_ping_target_block,
)
from services.rotation_v2.scheduling import resolve_candidates_for_snapshot
from utils.validation import is_enum_member, is_strict_int

_FILL_PING_INTERVAL_DELTA: Final[timedelta] = timedelta(minutes=FILL_PING_INTERVAL_MINUTES)
_FAIRNESS_WINDOW_DELTA: Final[timedelta] = timedelta(days=PLAYTIME_FAIRNESS_WINDOW_DAYS)


@dataclass(frozen=True, slots=True)
class _PendingOpenGap:
    slot: RotationSlotRecord
    team_name: str
    gap: BlockGapSpan
    target_block_utc: datetime
    carry_pinged_user_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class FillRankingTarget:
    """One slot and target block to rank fill candidates for in a shared snapshot read."""

    slot_id: UUID
    target_block_utc: datetime
    holder_user_id: int | None = None
    excluded_user_ids: frozenset[int] = frozenset()
    already_pinged_user_ids: frozenset[int] = frozenset()
    batch_size: int = FILL_PING_BATCH_SIZE

    def __post_init__(self) -> None:
        """Validates target block alignment, snowflakes, and batch size, and freezes user ID sets."""
        object.__setattr__(
            self,
            "target_block_utc",
            require_30m_grid(value=self.target_block_utc, field_name="target_block_utc"),
        )
        if self.holder_user_id is not None:
            validate_positive_snowflake(value=self.holder_user_id, field_name="holder_user_id")
        frozen_excluded = frozenset(self.excluded_user_ids)
        for uid in frozen_excluded:
            validate_positive_snowflake(value=uid, field_name="excluded_user_id")
        frozen_pinged = frozenset(self.already_pinged_user_ids)
        for uid in frozen_pinged:
            validate_positive_snowflake(value=uid, field_name="already_pinged_user_id")
        if not is_strict_int(self.batch_size) or self.batch_size < 1:
            raise ValueError("batch_size must be a positive integer")
        object.__setattr__(self, "excluded_user_ids", frozen_excluded)
        object.__setattr__(self, "already_pinged_user_ids", frozen_pinged)


@dataclass(frozen=True, slots=True)
class FillCandidateRankingResult:
    """Ranked candidates and next ping batch computed for a slot gap target block."""

    rotation: RotationRecord
    slot: RotationSlotRecord
    target_block_utc: datetime
    ranked_candidates: tuple[RankedFillCandidate, ...]
    batch: FillPingBatch


@dataclass(frozen=True, slots=True)
class OpenedFillRequest:
    """Newly created active OPEN fill request paired with its initial ping batch metadata."""

    fill_request: RotationFillRequestRecord
    slot: RotationSlotRecord
    team_name: str
    initial_ping_user_ids: tuple[int, ...]
    remaining_candidate_count: int
    has_more_candidates: bool


@dataclass(frozen=True, slots=True)
class OpenImminentFillsResult:
    """Summary of active/imminent OPEN fill requests created or replaced across target slots."""

    opened_fills: tuple[OpenedFillRequest, ...] = ()
    cancelled_fill_ids: tuple[UUID, ...] = ()
    cancelled_fill_message_ids: tuple[int, ...] = ()
    has_imminent_open_gaps: bool = False
    effects: tuple[NonChannelPostCommitEffect, ...] = ()


def compute_fill_request_wake_effects(
    *,
    fill_request: RotationFillRequestRecord,
) -> tuple[SchedulerWakeEffect, ...]:
    """Builds expire, next-ping, and block-rollover wake nudges for an active fill request."""
    effects: list[SchedulerWakeEffect] = [
        SchedulerWakeEffect(
            wake_kind=RotationWakeKind.FILL_EXPIRE,
            wake_at_utc=ensure_utc_datetime(fill_request.gap_end_utc),
            rotation_id=fill_request.rotation_id,
        )
    ]
    if fill_request.next_ping_at is not None:
        effects.append(
            SchedulerWakeEffect(
                wake_kind=RotationWakeKind.FILL_PING_DUE,
                wake_at_utc=ensure_utc_datetime(fill_request.next_ping_at),
                rotation_id=fill_request.rotation_id,
            )
        )
    rollover_at = ensure_utc_datetime(fill_request.current_target_block_utc) + BLOCK_STEP
    if rollover_at < ensure_utc_datetime(fill_request.gap_end_utc):
        effects.append(
            SchedulerWakeEffect(
                wake_kind=RotationWakeKind.FILL_BLOCK_ROLLOVER,
                wake_at_utc=rollover_at,
                rotation_id=fill_request.rotation_id,
            )
        )
    return sort_wake_effects(effects)


async def create_and_ping_fill_request_in_uow(
    *,
    uow: RotationUnitOfWork,
    rotation_id: UUID,
    slot: RotationSlotRecord,
    team_name: str,
    reason: RotationFillReason,
    gap_start_utc: datetime,
    gap_end_utc: datetime,
    current_target_block_utc: datetime,
    ranking: FillCandidateRankingResult | None,
    now_utc: datetime,
    holder_user_id: int | None = None,
    requested_by_user_id: int | None = None,
    carry_pinged_user_ids: Collection[int] = (),
) -> tuple[OpenedFillRequest, tuple[SchedulerWakeEffect, ...]]:
    """Persists an active fill request, records initial/carried pings, and returns wake nudges."""
    now = ensure_utc_datetime(now_utc)
    gap_start = require_30m_grid(value=gap_start_utc, field_name="gap_start_utc")
    gap_end = require_30m_grid(value=gap_end_utc, field_name="gap_end_utc")
    target_block = require_30m_grid(value=current_target_block_utc, field_name="current_target_block_utc")
    initial_ping_ids = ranking.batch.user_ids if ranking is not None else ()
    remaining_count = ranking.batch.remaining_unpinged_count if ranking is not None else 0
    has_more = ranking.batch.has_more if ranking is not None else False
    candidate_next_ping = now + _FILL_PING_INTERVAL_DELTA
    next_ping_at = candidate_next_ping if has_more and candidate_next_ping < gap_end else None

    created = await uow.fills.create(
        CreateFillRequestInput(
            rotation_id=rotation_id,
            slot_id=slot.id,
            reason=reason,
            gap_start_utc=gap_start,
            gap_end_utc=gap_end,
            current_target_block_utc=target_block,
            curr_time=now,
            holder_user_id=holder_user_id,
            requested_by_user_id=requested_by_user_id,
            next_ping_at=next_ping_at,
        )
    )
    persisted_pinged = tuple(dict.fromkeys((*carry_pinged_user_ids, *initial_ping_ids)))
    if persisted_pinged:
        created = await uow.fills.update_progress(
            UpdateFillRequestProgressInput(
                fill_request_id=created.id,
                curr_time=now,
                pinged_user_ids=persisted_pinged,
            )
        )
    opened = OpenedFillRequest(
        fill_request=created,
        slot=slot,
        team_name=team_name,
        initial_ping_user_ids=initial_ping_ids,
        remaining_candidate_count=remaining_count,
        has_more_candidates=has_more,
    )
    return opened, compute_fill_request_wake_effects(fill_request=created)


async def rank_fill_candidates_batch_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    rotation_id: UUID,
    targets: Sequence[FillRankingTarget],
    now_utc: datetime,
    membership: ServerMembershipSnapshot | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    preloaded_candidates: LoadedSchedulingCandidates | None = None,
    use_cache: bool = True,
) -> dict[tuple[UUID, datetime], FillCandidateRankingResult]:
    """Ranks eligible fill candidates for multiple slot gaps using a single scheduling snapshot read."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    validate_membership_server(server_id=server_id, membership=membership)
    now = ensure_utc_datetime(now_utc)
    if not targets:
        return {}

    # Validate target timing and uniqueness upfront before issuing any snapshot or candidate queries.
    # Field-level shape checks (snowflakes, grid alignment, batch_size) run in FillRankingTarget.__post_init__.
    normalized_targets: list[tuple[FillRankingTarget, datetime]] = []
    seen_target_keys: set[tuple[UUID, datetime]] = set()
    for target in targets:
        target_block = target.target_block_utc
        if target_block + BLOCK_STEP <= now:
            raise ValueError("target_block_utc must not have already ended")
        key = (target.slot_id, target_block)
        if key in seen_target_keys:
            raise ValueError(f"Duplicate fill ranking target for slot '{target.slot_id}' at {target_block.isoformat()}")
        seen_target_keys.add(key)
        normalized_targets.append((target, target_block))

    earliest_target_block = min(block for _, block in normalized_targets)
    latest_target_block = max(block for _, block in normalized_targets)
    window_start = floor_30m(ts=now)
    availability_end = latest_target_block + MAX_SHIFT_SPAN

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
        return {}
    if snapshot.rotation.status is not RotationStatus.RUNNING:
        return {}

    slots_by_id = {slot.id: slot for slot in snapshot.slots}
    matched_targets = [
        (target, target_block, slots_by_id[target.slot_id])
        for target, target_block in normalized_targets
        if target.slot_id in slots_by_id
    ]
    if not matched_targets:
        return {}

    loader = candidate_loader if candidate_loader is not None else load_scheduling_candidates
    _, solver_candidates = await resolve_candidates_for_snapshot(
        loaded_candidates=preloaded_candidates,
        loader=loader,
        server_id=server_id,
        members=snapshot.members,
        opt_outs=snapshot.opt_outs,
        window_start_utc=earliest_target_block,
        availability_end_utc=availability_end,
        now_utc=now,
        membership=membership,
        use_cache=use_cache,
    )

    # Precompute shared structures once across all requested gaps.
    unique_slots = tuple(dict.fromkeys(slot for _, _, slot in matched_targets))
    engine_slots_by_id = {
        engine_slot.slot_id: engine_slot
        for engine_slot in engine_slots_from_snapshot(teams=snapshot.teams, slots=unique_slots)
    }
    external_busy = external_busy_blocks_from_records(blocks=snapshot.other_running_server_blocks)
    rolling_playtime = dict(snapshot.rolling_7d_playtime_seconds)

    results: dict[tuple[UUID, datetime], FillCandidateRankingResult] = {}
    for target, target_block, slot_record in matched_targets:
        ranked = rank_fill_candidates(
            request=FillRankingRequest(
                now_utc=now,
                target_block_utc=target_block,
                slot=engine_slots_by_id[slot_record.id],
                candidates=solver_candidates,
                rotation_blocks=snapshot.rotation_blocks,
                other_running_server_blocks=external_busy,
                rolling_7d_playtime_seconds=rolling_playtime,
                holder_user_id=target.holder_user_id,
                excluded_user_ids=target.excluded_user_ids,
            )
        )
        batch = select_next_fill_ping_batch(
            ranked=ranked,
            already_pinged_user_ids=target.already_pinged_user_ids,
            batch_size=target.batch_size,
        )
        results[(slot_record.id, target_block)] = FillCandidateRankingResult(
            rotation=snapshot.rotation,
            slot=slot_record,
            target_block_utc=target_block,
            ranked_candidates=ranked,
            batch=batch,
        )
    return results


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
    target_block = require_30m_grid(value=target_block_utc, field_name="target_block_utc")
    results = await rank_fill_candidates_batch_in_uow(
        uow=uow,
        server_id=server_id,
        rotation_id=rotation_id,
        targets=(
            FillRankingTarget(
                slot_id=slot_id,
                target_block_utc=target_block,
                holder_user_id=holder_user_id,
                excluded_user_ids=frozenset(excluded_user_ids),
                already_pinged_user_ids=frozenset(already_pinged_user_ids),
                batch_size=batch_size,
            ),
        ),
        now_utc=now_utc,
        membership=membership,
        candidate_loader=candidate_loader,
        preloaded_candidates=preloaded_candidates,
        use_cache=use_cache,
    )
    return results.get((slot_id, target_block))


async def open_imminent_open_fills_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    locked_rotation: RotationRecord,
    slot_ids: Collection[UUID],
    reason: RotationFillReason,
    now_utc: datetime,
    requested_by_user_id: int | None = None,
    excluded_user_ids_by_slot: Mapping[UUID, Collection[int]] | None = None,
    carry_pinged_fills: Sequence[RotationFillRequestRecord] = (),
    unsent_ping_user_ids_by_fill: Mapping[UUID, Collection[int]] | None = None,
    membership: ServerMembershipSnapshot | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    preloaded_candidates: LoadedSchedulingCandidates | None = None,
    use_cache: bool = True,
) -> OpenImminentFillsResult:
    """Opens bounded imminent OPEN fill requests and ranks initial ping batches in one snapshot read."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    validate_membership_server(server_id=server_id, membership=membership)
    now = ensure_utc_datetime(now_utc)
    if not is_enum_member(reason, RotationFillReason):
        raise ValueError(f"Unsupported fill reason: {reason!r}")
    if requested_by_user_id is not None:
        validate_positive_snowflake(value=requested_by_user_id, field_name="requested_by_user_id")
    # Validate excluded snowflakes upfront so invalid inputs never fail after Phase 1 closes stale fills.
    normalized_excluded_by_slot: dict[UUID, frozenset[int]] = {}
    if excluded_user_ids_by_slot:
        for slot_id, raw_uids in excluded_user_ids_by_slot.items():
            frozen_uids = frozenset(raw_uids)
            for uid in frozen_uids:
                validate_positive_snowflake(value=uid, field_name="excluded_user_id")
            normalized_excluded_by_slot[slot_id] = frozen_uids
    normalized_unsent_by_fill: dict[UUID, frozenset[int]] = {}
    if unsent_ping_user_ids_by_fill:
        for fill_id, raw_uids in unsent_ping_user_ids_by_fill.items():
            frozen_uids = frozenset(raw_uids)
            for uid in frozen_uids:
                validate_positive_snowflake(value=uid, field_name="unsent_ping_user_id")
            normalized_unsent_by_fill[fill_id] = frozen_uids
    if locked_rotation.server_id != server_id:
        raise ValueError(
            f"locked_rotation ({locked_rotation.server_id}, {locked_rotation.id}) does not match server ({server_id})"
        )
    if not slot_ids or locked_rotation.status is not RotationStatus.RUNNING or locked_rotation.horizon_end_utc is None:
        return OpenImminentFillsResult()

    current_block = floor_30m(ts=now)
    horizon_end = ensure_utc_datetime(locked_rotation.horizon_end_utc)
    # Bound OPEN fills strictly to the active/imminent window so far-future gaps do not spam wakes.
    imminent_end = min(compute_auto_schedule_start_utc(now_utc=now), horizon_end)
    if imminent_end <= current_block:
        return OpenImminentFillsResult()

    teams = await uow.structure.list_teams(server_id=server_id, rotation_id=locked_rotation.id)
    if not teams:
        return OpenImminentFillsResult()
    slots = await uow.structure.list_slots(server_id=server_id, rotation_id=locked_rotation.id)
    if not slots:
        return OpenImminentFillsResult()
    target_slot_id_set = frozenset(slot_ids)
    ordered_targets = [
        (team, slot) for team, slot in order_slots_with_teams(teams=teams, slots=slots) if slot.id in target_slot_id_set
    ]
    if not ordered_targets:
        return OpenImminentFillsResult()

    blocks = await uow.schedule.get_blocks(
        GetBlocksInput(
            rotation_id=locked_rotation.id,
            server_id=server_id,
            start_utc=current_block,
            end_utc=imminent_end,
        )
    )
    active_fills = await uow.fills.list_active_for_rotation(rotation_id=locked_rotation.id)

    occupied_by_slot: dict[UUID, set[datetime]] = {}
    needs_cover_by_slot_user: dict[tuple[UUID, int], set[datetime]] = {}
    for block in blocks:
        block_start = ensure_utc_datetime(block.block_start_utc)
        occupied_by_slot.setdefault(block.slot_id, set()).add(block_start)
        if block.state is RotationBlockState.NEEDS_COVER:
            needs_cover_by_slot_user.setdefault((block.slot_id, block.user_id), set()).add(block_start)

    active_open_fills_by_slot: dict[UUID, list[RotationFillRequestRecord]] = {}
    active_holder_fills_by_slot: dict[UUID, list[RotationFillRequestRecord]] = {}
    for fill in active_fills:
        if fill.status is not RotationFillStatus.ACTIVE:
            continue
        if fill.holder_user_id is None:
            active_open_fills_by_slot.setdefault(fill.slot_id, []).append(fill)
        else:
            active_holder_fills_by_slot.setdefault(fill.slot_id, []).append(fill)
    carried_open_fills_by_slot: dict[UUID, list[RotationFillRequestRecord]] = {}
    for fill in carry_pinged_fills:
        if fill.holder_user_id is None and fill.rotation_id == locked_rotation.id:
            carried_open_fills_by_slot.setdefault(fill.slot_id, []).append(fill)

    has_imminent_open_gaps = False
    cancelled_fill_ids: list[UUID] = []
    cancelled_fill_id_set: set[UUID] = set()
    cancelled_fill_message_ids: list[int] = []
    pending_gaps: list[_PendingOpenGap] = []
    ranking_targets: list[FillRankingTarget] = []

    # Phase 1: Identify open gaps, deduplicate covered OPEN fills, and cancel narrower/stale overlapping ones.
    for team, slot in ordered_targets:
        open_gaps = compute_open_block_gaps(
            start_utc=current_block,
            end_utc=imminent_end,
            occupied_block_starts=occupied_by_slot.get(slot.id, set()),
        )
        if not open_gaps:
            continue
        has_imminent_open_gaps = True
        slot_open_fills = active_open_fills_by_slot.get(slot.id, ())
        slot_holder_fills = active_holder_fills_by_slot.get(slot.id, ())

        for gap in open_gaps:
            target_block = resolve_fill_ping_target_block(
                gap_start_utc=gap.start_utc,
                gap_end_utc=gap.end_utc,
                now_utc=now,
            )
            # Brief openings (< 15m remaining) skip fill requests and pings but still show on the sticky board.
            if target_block is None:
                continue

            overlapping_open = [
                fill
                for fill in slot_open_fills
                if fill.id not in cancelled_fill_id_set
                and ensure_utc_datetime(fill.gap_start_utc) < gap.end_utc
                and ensure_utc_datetime(fill.gap_end_utc) > gap.start_utc
            ]
            already_covered = any(
                ensure_utc_datetime(fill.gap_start_utc) <= gap.start_utc
                and ensure_utc_datetime(fill.gap_end_utc) >= gap.end_utc
                for fill in overlapping_open
            )
            if already_covered:
                continue

            # Guard against PostgreSQL excl_rotation_fill_requests_active_slot_gap: cancel stale
            # holder-backed fills with no live NEEDS_COVER blocks, and skip creation if a live one overlaps.
            overlapping_holder = [
                fill
                for fill in slot_holder_fills
                if fill.id not in cancelled_fill_id_set
                and ensure_utc_datetime(fill.gap_start_utc) < gap.end_utc
                and ensure_utc_datetime(fill.gap_end_utc) > gap.start_utc
            ]
            blocked_by_live_holder = False
            stale_holder_fills: list[RotationFillRequestRecord] = []
            for holder_fill in overlapping_holder:
                assert holder_fill.holder_user_id is not None
                fill_start = ensure_utc_datetime(holder_fill.gap_start_utc)
                fill_end = ensure_utc_datetime(holder_fill.gap_end_utc)
                holder_cover_ticks = needs_cover_by_slot_user.get((slot.id, holder_fill.holder_user_id), set())
                has_live_cover_block = any(
                    max(current_block, fill_start) <= tick < min(imminent_end, fill_end) for tick in holder_cover_ticks
                )
                if has_live_cover_block:
                    blocked_by_live_holder = True
                else:
                    stale_holder_fills.append(holder_fill)
            if blocked_by_live_holder:
                continue

            # Carry over already-pinged users from overlapping OPEN fills (including any just closed
            # by a partial claim) that share the same target block so players are not re-pinged immediately.
            # Exclude pings that have not been dispatched to Discord yet (e.g. from an earlier eviction in
            # the same batch) so the superseding fill ranks a single fresh batch of up to 10.
            carried_pinged: list[int] = []
            for stale_fill in (*overlapping_open, *carried_open_fills_by_slot.get(slot.id, ())):
                if (
                    ensure_utc_datetime(stale_fill.gap_start_utc) < gap.end_utc
                    and ensure_utc_datetime(stale_fill.gap_end_utc) > gap.start_utc
                    and ensure_utc_datetime(stale_fill.current_target_block_utc) == target_block
                ):
                    unsent_for_fill = normalized_unsent_by_fill.get(stale_fill.id, frozenset())
                    carried_pinged.extend(uid for uid in stale_fill.pinged_user_ids if uid not in unsent_for_fill)
            carry_pinged_ordered = tuple(dict.fromkeys(carried_pinged))
            carry_pinged_set = frozenset(carry_pinged_ordered)

            for stale_fill in (*overlapping_open, *stale_holder_fills):
                closed = await uow.fills.close(
                    CloseFillRequestInput(
                        fill_request_id=stale_fill.id,
                        status=RotationFillStatus.CANCELLED,
                        curr_time=now,
                    )
                )
                cancelled_fill_id_set.add(stale_fill.id)
                cancelled_fill_ids.append(closed.id)
                if stale_fill.prompt_message_id is not None:
                    cancelled_fill_message_ids.append(stale_fill.prompt_message_id)

            excluded = normalized_excluded_by_slot.get(slot.id, frozenset())
            pending_gaps.append(
                _PendingOpenGap(
                    slot=slot,
                    team_name=team.name,
                    gap=gap,
                    target_block_utc=target_block,
                    carry_pinged_user_ids=carry_pinged_ordered,
                )
            )
            ranking_targets.append(
                FillRankingTarget(
                    slot_id=slot.id,
                    target_block_utc=target_block,
                    holder_user_id=None,
                    excluded_user_ids=excluded,
                    already_pinged_user_ids=carry_pinged_set,
                )
            )

    opened_fills: list[OpenedFillRequest] = []
    effects: list[NonChannelPostCommitEffect] = []

    # Phase 2: Rank all pending gaps in one snapshot read and persist their OPEN fill requests.
    if pending_gaps:
        rankings = await rank_fill_candidates_batch_in_uow(
            uow=uow,
            server_id=server_id,
            rotation_id=locked_rotation.id,
            targets=ranking_targets,
            now_utc=now,
            membership=membership,
            candidate_loader=candidate_loader,
            preloaded_candidates=preloaded_candidates,
            use_cache=use_cache,
        )
        for pending in pending_gaps:
            ranking = rankings.get((pending.slot.id, pending.target_block_utc))
            opened, wakes = await create_and_ping_fill_request_in_uow(
                uow=uow,
                rotation_id=locked_rotation.id,
                slot=pending.slot,
                team_name=pending.team_name,
                reason=reason,
                gap_start_utc=pending.gap.start_utc,
                gap_end_utc=pending.gap.end_utc,
                current_target_block_utc=pending.target_block_utc,
                ranking=ranking,
                now_utc=now,
                holder_user_id=None,
                requested_by_user_id=requested_by_user_id,
                carry_pinged_user_ids=pending.carry_pinged_user_ids,
            )
            opened_fills.append(opened)
            effects.extend(wakes)

    if has_imminent_open_gaps or opened_fills or cancelled_fill_ids:
        effects.append(
            StickyBoardEffect(
                server_id=server_id,
                channel_id=locked_rotation.channel_id,
                rotation_id=locked_rotation.id,
            )
        )

    return OpenImminentFillsResult(
        opened_fills=tuple(opened_fills),
        cancelled_fill_ids=tuple(dict.fromkeys(cancelled_fill_ids)),
        cancelled_fill_message_ids=tuple(dict.fromkeys(cancelled_fill_message_ids)),
        has_imminent_open_gaps=has_imminent_open_gaps,
        effects=merge_post_commit_effects(effects),
    )
