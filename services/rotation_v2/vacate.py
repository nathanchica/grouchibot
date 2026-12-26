"""Unified block vacation, cleanup, and follow-up scheduling services for rotation v2."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Final
from uuid import UUID

from data.common.validators import ensure_utc_datetime, validate_positive_snowflake
from data.rotation_v2.constants import (
    RotationBlockState,
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationOptOutReason,
    RotationPlaytimeEndReason,
    RotationStatus,
    RotationWakeKind,
)
from data.rotation_v2.grid import BLOCK_STEP, floor_30m
from data.rotation_v2.protocols import RotationUnitOfWork
from data.rotation_v2.types import (
    RotationBlockRecord,
    RotationCheckinRecord,
    RotationFillRequestRecord,
    RotationPlaytimeSessionRecord,
    RotationRecord,
)
from data.rotation_v2.validators import (
    CloseFillRequestInput,
    DeleteBlocksInput,
    GetBlocksInput,
    RecordOptOutsInput,
    ResolveCheckinInput,
    RotationOptOutWrite,
    UpdateBlocksStateInput,
)
from services.rotation_v2.constants import (
    CHECKIN_LEAD_MINUTES,
    MAX_SHIFT_SPAN,
    RotationBlockVacateReason,
)
from services.rotation_v2.effects import (
    NonChannelPostCommitEffect,
    SchedulerWakeEffect,
    StickyBoardEffect,
    merge_post_commit_effects,
)
from services.rotation_v2.eligibility import (
    LoadedSchedulingCandidates,
    SchedulingCandidateLoaderProtocol,
    ServerMembershipSnapshot,
    validate_membership_server,
)
from services.rotation_v2.fills import (
    FillRankingTarget,
    OpenedFillRequest,
    create_and_ping_fill_request_in_uow,
    open_imminent_open_fills_in_uow,
    rank_fill_candidates_batch_in_uow,
)
from services.rotation_v2.grid import (
    compute_auto_schedule_start_utc,
    iter_30m_blocks,
    order_slots_with_teams,
    resolve_fill_ping_target_block,
)
from services.rotation_v2.playtime import close_playtime_session_in_uow
from services.rotation_v2.scheduling import ScheduleFillResult, fill_open_blocks_in_uow
from utils.validation import is_enum_member

_CHECKIN_LEAD_DELTA: Final[timedelta] = timedelta(minutes=CHECKIN_LEAD_MINUTES)


def _empty_unsent_pings_map() -> Mapping[UUID, frozenset[int]]:
    return MappingProxyType({})


@dataclass(frozen=True, slots=True)
class _ShrunkenHolderFillPlan:
    original_fill: RotationFillRequestRecord
    holder_user_id: int
    gap_end_utc: datetime
    target_block_utc: datetime | None
    carry_pinged_user_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class VacateBlocksSpec:
    """Parameters governing a unified block vacation, cleanup, and follow-up scheduling pass."""

    reason: RotationBlockVacateReason
    blocks_to_vacate: tuple[RotationBlockRecord, ...]
    now_utc: datetime
    opt_out_reason: RotationOptOutReason | None = None
    playtime_end_reason: RotationPlaytimeEndReason | None = None
    fill_reason: RotationFillReason | None = None
    requested_by_user_id: int | None = None
    excluded_user_ids: frozenset[int] = frozenset()
    # Users excluded only from immediate fill pings (not rotation-wide auto-scheduling).
    fill_excluded_user_ids: frozenset[int] = frozenset()
    unsent_ping_user_ids_by_fill: Mapping[UUID, Collection[int]] = field(default_factory=_empty_unsent_pings_map)
    reschedule_future: bool = True
    open_imminent_fills: bool = True

    def __post_init__(self) -> None:
        """Validates enum members, requester/excluded snowflakes, UTC timestamp, and fill reason coupling."""
        if not is_enum_member(self.reason, RotationBlockVacateReason):
            raise ValueError(f"Unsupported vacate reason: {self.reason!r}")
        if self.opt_out_reason is not None and not is_enum_member(self.opt_out_reason, RotationOptOutReason):
            raise ValueError(f"Unsupported opt-out reason: {self.opt_out_reason!r}")
        if self.playtime_end_reason is not None and not is_enum_member(
            self.playtime_end_reason,
            RotationPlaytimeEndReason,
        ):
            raise ValueError(f"Unsupported playtime end reason: {self.playtime_end_reason!r}")
        if self.fill_reason is not None and not is_enum_member(self.fill_reason, RotationFillReason):
            raise ValueError(f"Unsupported fill reason: {self.fill_reason!r}")
        if self.requested_by_user_id is not None:
            validate_positive_snowflake(value=self.requested_by_user_id, field_name="requested_by_user_id")
        frozen_excluded = frozenset(self.excluded_user_ids)
        for uid in frozen_excluded:
            validate_positive_snowflake(value=uid, field_name="excluded_user_id")
        frozen_fill_excluded = frozenset(self.fill_excluded_user_ids)
        for uid in frozen_fill_excluded:
            validate_positive_snowflake(value=uid, field_name="fill_excluded_user_id")
        frozen_unsent_pings: dict[UUID, frozenset[int]] = {}
        for fill_id, raw_uids in self.unsent_ping_user_ids_by_fill.items():
            frozen_uids = frozenset(raw_uids)
            for uid in frozen_uids:
                validate_positive_snowflake(value=uid, field_name="unsent_ping_user_id")
            if frozen_uids:
                frozen_unsent_pings[fill_id] = frozen_uids
        if self.open_imminent_fills and self.fill_reason is None:
            raise ValueError("fill_reason is required when open_imminent_fills is True")
        object.__setattr__(self, "blocks_to_vacate", tuple(self.blocks_to_vacate))
        object.__setattr__(self, "excluded_user_ids", frozen_excluded)
        object.__setattr__(self, "fill_excluded_user_ids", frozen_fill_excluded)
        object.__setattr__(self, "unsent_ping_user_ids_by_fill", MappingProxyType(frozen_unsent_pings))
        object.__setattr__(self, "now_utc", ensure_utc_datetime(self.now_utc))


@dataclass(frozen=True, slots=True)
class VacateBlocksResult:
    """Outcome of vacating blocks, closing playtime, cancelling prompts, and re-covering gaps."""

    rotation: RotationRecord
    vacated_blocks: tuple[RotationBlockRecord, ...] = ()
    closed_sessions: tuple[RotationPlaytimeSessionRecord, ...] = ()
    cancelled_checkin_ids: tuple[UUID, ...] = ()
    cancelled_checkin_message_ids: tuple[int, ...] = ()
    cancelled_fill_ids: tuple[UUID, ...] = ()
    cancelled_fill_message_ids: tuple[int, ...] = ()
    recorded_opt_out_count: int = 0
    fill_result: ScheduleFillResult | None = None
    opened_fills: tuple[OpenedFillRequest, ...] = ()
    has_imminent_open_gaps: bool = False
    effects: tuple[NonChannelPostCommitEffect, ...] = ()


def _has_vacated_future_block_extending_imminent_gap(
    *,
    vacated_blocks: Sequence[RotationBlockRecord],
    remaining_blocks: Sequence[RotationBlockRecord],
    current_block: datetime,
    auto_start: datetime,
    horizon_end: datetime,
) -> bool:
    """Returns True when a still-open vacated future block extends an active or imminent OPEN span."""
    scan_end = min(auto_start, horizon_end)
    if scan_end <= current_block:
        return False
    occupied_by_slot: dict[UUID, set[datetime]] = {}
    for block in remaining_blocks:
        occupied_by_slot.setdefault(block.slot_id, set()).add(ensure_utc_datetime(block.block_start_utc))
    for block in vacated_blocks:
        block_start = ensure_utc_datetime(block.block_start_utc)
        if block_start < auto_start or block_start >= horizon_end:
            continue
        slot_occupied = occupied_by_slot.get(block.slot_id, set())
        if block_start in slot_occupied:
            continue
        cursor = block_start - BLOCK_STEP
        while cursor >= current_block:
            if cursor in slot_occupied:
                break
            if cursor < scan_end:
                return True
            cursor -= BLOCK_STEP
    return False


def _find_exposed_checkin_wake(
    *,
    remaining_blocks: Sequence[RotationBlockRecord],
    affected_slot_ids: Collection[UUID],
    active_checkins: Sequence[RotationCheckinRecord],
    current_block: datetime,
    rotation_id: UUID,
) -> SchedulerWakeEffect | None:
    """Finds the earliest remaining unconfirmed shift head on affected slots needing a check-in wake."""
    if not remaining_blocks or not affected_slot_ids:
        return None
    blocks_by_key = {
        (block.slot_id, ensure_utc_datetime(block.block_start_utc)): block
        for block in remaining_blocks
        if block.slot_id in affected_slot_ids
    }
    # Match wakes.py (~has_active_checkin) so already-PINGED shifts do not emit spurious wakes.
    active_checkin_keys = {
        (checkin.slot_id, checkin.user_id, ensure_utc_datetime(checkin.shift_start_utc))
        for checkin in active_checkins
        if checkin.status is RotationCheckinStatus.PINGED
    }
    earliest_start: datetime | None = None
    for (slot_id, block_start), block in blocks_by_key.items():
        if block.state is not RotationBlockState.UNCONFIRMED or block_start < current_block:
            continue
        if (slot_id, block.user_id, block_start) in active_checkin_keys:
            continue
        prev_start = block_start - BLOCK_STEP
        prev_block = blocks_by_key.get((slot_id, prev_start))
        has_valid_prev = (
            prev_block is not None
            and prev_block.user_id == block.user_id
            and prev_start >= current_block
            and not block.starts_new_stint
        )
        if not has_valid_prev and (earliest_start is None or block_start < earliest_start):
            earliest_start = block_start
    if earliest_start is None:
        return None
    return SchedulerWakeEffect(
        wake_kind=RotationWakeKind.CHECKIN_DUE,
        wake_at_utc=earliest_start - _CHECKIN_LEAD_DELTA,
        rotation_id=rotation_id,
    )


def _find_exposed_playtime_boundary_wake(
    *,
    remaining_blocks: Sequence[RotationBlockRecord],
    affected_slot_ids: Collection[UUID],
    current_block: datetime,
    rotation_id: UUID,
) -> SchedulerWakeEffect | None:
    """Finds the earliest remaining confirmed/cover stint boundary on affected slots."""
    if not remaining_blocks or not affected_slot_ids:
        return None
    blocks_by_key = {
        (block.slot_id, ensure_utc_datetime(block.block_start_utc)): block
        for block in remaining_blocks
        if block.slot_id in affected_slot_ids
    }
    earliest_boundary: datetime | None = None
    for (slot_id, block_start), block in blocks_by_key.items():
        if block.state is RotationBlockState.UNCONFIRMED:
            continue
        # Match wakes.py transition-only semantics: emit ends of active/future stints
        # and starts of exposed future stints whose predecessor is no longer continuous.
        if block_start >= current_block:
            next_start = block_start + BLOCK_STEP
            next_block = blocks_by_key.get((slot_id, next_start))
            has_continuous_next = (
                next_block is not None
                and next_block.user_id == block.user_id
                and next_block.state is not RotationBlockState.UNCONFIRMED
                and not next_block.starts_new_stint
            )
            if not has_continuous_next and (earliest_boundary is None or next_start < earliest_boundary):
                earliest_boundary = next_start
        if block_start > current_block:
            prev_block = blocks_by_key.get((slot_id, block_start - BLOCK_STEP))
            has_continuous_prev = (
                prev_block is not None
                and prev_block.user_id == block.user_id
                and prev_block.state is not RotationBlockState.UNCONFIRMED
                and not block.starts_new_stint
            )
            if not has_continuous_prev and (earliest_boundary is None or block_start < earliest_boundary):
                earliest_boundary = block_start
    if earliest_boundary is None:
        return None
    return SchedulerWakeEffect(
        wake_kind=RotationWakeKind.PLAYTIME_BOUNDARY,
        wake_at_utc=earliest_boundary,
        rotation_id=rotation_id,
    )


def _append_earlier_wake(
    *,
    effect_groups: list[Sequence[NonChannelPostCommitEffect]],
    candidate: SchedulerWakeEffect | None,
) -> None:
    """Appends `candidate` when no wake of the same kind is already scheduled at or before it."""
    if candidate is None:
        return
    earliest_existing = min(
        (
            effect.wake_at_utc
            for group in effect_groups
            for effect in group
            if isinstance(effect, SchedulerWakeEffect) and effect.wake_kind is candidate.wake_kind
        ),
        default=None,
    )
    if earliest_existing is None or candidate.wake_at_utc < earliest_existing:
        effect_groups.append((candidate,))


async def reconcile_partial_holder_fills_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    locked_rotation: RotationRecord,
    cancelled_holder_fills: Sequence[RotationFillRequestRecord],
    vacated_blocks: Sequence[RotationBlockRecord],
    current_block: datetime,
    now_utc: datetime,
    open_imminent_fills: bool,
    excluded_user_ids: frozenset[int],
    membership: ServerMembershipSnapshot | None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None,
    preloaded_candidates: LoadedSchedulingCandidates | None,
    use_cache: bool,
) -> tuple[tuple[OpenedFillRequest, ...], tuple[SchedulerWakeEffect, ...]]:
    """Shrinks or reverts unvacated NEEDS_COVER blocks after a holder-backed fill was cancelled."""
    if not cancelled_holder_fills:
        return (), ()

    vacated_by_slot_user: dict[tuple[UUID, int], set[datetime]] = {}
    for block in vacated_blocks:
        vacated_by_slot_user.setdefault((block.slot_id, block.user_id), set()).add(
            ensure_utc_datetime(block.block_start_utc)
        )

    # Skip the extra DB read when every active/future block of the cancelled cover window was vacated.
    # Clamp to current_block so rolling multi-block fills (gap_start_utc < current_block) never read
    # or mutate historical NEEDS_COVER rows.
    partial_fills: list[tuple[RotationFillRequestRecord, datetime, datetime]] = []
    for fill in cancelled_holder_fills:
        if fill.holder_user_id is None:
            continue
        effective_start = max(ensure_utc_datetime(fill.gap_start_utc), current_block)
        gap_end = ensure_utc_datetime(fill.gap_end_utc)
        if effective_start >= gap_end:
            continue
        vacated_ticks = vacated_by_slot_user.get((fill.slot_id, fill.holder_user_id), set())
        all_ticks = iter_30m_blocks(start_utc=effective_start, end_utc=gap_end)
        if not all(tick in vacated_ticks for tick in all_ticks):
            partial_fills.append((fill, effective_start, gap_end))

    if not partial_fills:
        return (), ()

    auto_start = compute_auto_schedule_start_utc(now_utc=now_utc)
    shrunken_plans: list[_ShrunkenHolderFillPlan] = []
    wake_effects: list[SchedulerWakeEffect] = []
    for fill, effective_start, gap_end in partial_fills:
        assert fill.holder_user_id is not None
        slot_blocks = await uow.schedule.get_blocks(
            GetBlocksInput(
                rotation_id=locked_rotation.id,
                server_id=server_id,
                start_utc=effective_start,
                end_utc=gap_end,
                slot_id=fill.slot_id,
                user_id=fill.holder_user_id,
            )
        )
        remaining_cover = sorted(
            (block for block in slot_blocks if block.state is RotationBlockState.NEEDS_COVER),
            key=lambda block: ensure_utc_datetime(block.block_start_utc),
        )
        if not remaining_cover:
            continue

        remaining_by_start = {ensure_utc_datetime(block.block_start_utc): block for block in remaining_cover}
        active_head: list[RotationBlockRecord] = []
        if current_block in remaining_by_start:
            cursor = current_block
            while cursor in remaining_by_start:
                active_head.append(remaining_by_start[cursor])
                cursor += BLOCK_STEP
        active_head_starts = {ensure_utc_datetime(block.block_start_utc) for block in active_head}
        detached_starts = tuple(
            ensure_utc_datetime(block.block_start_utc)
            for block in remaining_cover
            if ensure_utc_datetime(block.block_start_utc) not in active_head_starts
        )

        # Detached or future NEEDS_COVER blocks no longer belong to an active cover search.
        # Keep detached blocks inside the imminent window (< auto_start) CONFIRMED so they never
        # fall into UNCONFIRMED past their check-in deadline; revert future ones for check-in.
        if detached_starts:
            detached_imminent_starts = tuple(start for start in detached_starts if start < auto_start)
            detached_future_starts = tuple(start for start in detached_starts if start >= auto_start)
            if detached_imminent_starts:
                await uow.schedule.update_blocks_state(
                    UpdateBlocksStateInput(
                        rotation_id=locked_rotation.id,
                        server_id=server_id,
                        slot_id=fill.slot_id,
                        block_starts_utc=detached_imminent_starts,
                        new_state=RotationBlockState.CONFIRMED,
                        curr_time=now_utc,
                    )
                )
                wake_effects.append(
                    SchedulerWakeEffect(
                        wake_kind=RotationWakeKind.PLAYTIME_BOUNDARY,
                        wake_at_utc=detached_imminent_starts[0],
                        rotation_id=locked_rotation.id,
                    )
                )
            if detached_future_starts:
                await uow.schedule.update_blocks_state(
                    UpdateBlocksStateInput(
                        rotation_id=locked_rotation.id,
                        server_id=server_id,
                        slot_id=fill.slot_id,
                        block_starts_utc=detached_future_starts,
                        new_state=RotationBlockState.UNCONFIRMED,
                        curr_time=now_utc,
                    )
                )

        if not active_head:
            continue
        if not open_imminent_fills:
            await uow.schedule.update_blocks_state(
                UpdateBlocksStateInput(
                    rotation_id=locked_rotation.id,
                    server_id=server_id,
                    slot_id=fill.slot_id,
                    block_starts_utc=tuple(ensure_utc_datetime(block.block_start_utc) for block in active_head),
                    new_state=RotationBlockState.CONFIRMED,
                    curr_time=now_utc,
                )
            )
            continue

        remaining_head_end = ensure_utc_datetime(active_head[-1].block_start_utc) + BLOCK_STEP
        target_block = resolve_fill_ping_target_block(
            gap_start_utc=current_block,
            gap_end_utc=remaining_head_end,
            now_utc=now_utc,
        )
        carry_pinged: tuple[int, ...] = (
            tuple(dict.fromkeys(fill.pinged_user_ids))
            if target_block is not None and target_block == ensure_utc_datetime(fill.current_target_block_utc)
            else ()
        )
        shrunken_plans.append(
            _ShrunkenHolderFillPlan(
                original_fill=fill,
                holder_user_id=fill.holder_user_id,
                gap_end_utc=remaining_head_end,
                target_block_utc=target_block,
                carry_pinged_user_ids=carry_pinged,
            )
        )

    if not shrunken_plans:
        return (), tuple(wake_effects)

    teams = await uow.structure.list_teams(server_id=server_id, rotation_id=locked_rotation.id)
    slots = await uow.structure.list_slots(server_id=server_id, rotation_id=locked_rotation.id)
    slot_meta = {slot.id: (team.name, slot) for team, slot in order_slots_with_teams(teams=teams, slots=slots)}

    ranking_targets = [
        FillRankingTarget(
            slot_id=plan.original_fill.slot_id,
            target_block_utc=plan.target_block_utc,
            holder_user_id=plan.holder_user_id,
            excluded_user_ids=excluded_user_ids,
            already_pinged_user_ids=frozenset(plan.carry_pinged_user_ids),
        )
        for plan in shrunken_plans
        if plan.target_block_utc is not None
    ]
    rankings = (
        await rank_fill_candidates_batch_in_uow(
            uow=uow,
            server_id=server_id,
            rotation_id=locked_rotation.id,
            targets=ranking_targets,
            now_utc=now_utc,
            membership=membership,
            candidate_loader=candidate_loader,
            preloaded_candidates=preloaded_candidates,
            use_cache=use_cache,
        )
        if ranking_targets
        else {}
    )

    opened_fills: list[OpenedFillRequest] = []
    for plan in shrunken_plans:
        meta = slot_meta.get(plan.original_fill.slot_id)
        if meta is None:
            continue
        team_name, slot = meta
        ranking = (
            rankings.get((plan.original_fill.slot_id, plan.target_block_utc))
            if plan.target_block_utc is not None
            else None
        )
        opened, wakes = await create_and_ping_fill_request_in_uow(
            uow=uow,
            rotation_id=locked_rotation.id,
            slot=slot,
            team_name=team_name,
            reason=RotationFillReason.COVER_REQUESTED,
            gap_start_utc=current_block,
            gap_end_utc=plan.gap_end_utc,
            current_target_block_utc=plan.target_block_utc or current_block,
            ranking=ranking,
            now_utc=now_utc,
            holder_user_id=plan.holder_user_id,
            requested_by_user_id=plan.original_fill.requested_by_user_id,
            carry_pinged_user_ids=plan.carry_pinged_user_ids,
        )
        opened_fills.append(opened)
        wake_effects.extend(wakes)

    return tuple(opened_fills), tuple(wake_effects)


async def vacate_blocks_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    locked_rotation: RotationRecord,
    spec: VacateBlocksSpec,
    membership: ServerMembershipSnapshot | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    preloaded_candidates: LoadedSchedulingCandidates | None = None,
    use_cache: bool = True,
) -> VacateBlocksResult:
    """Deletes vacated blocks, closes playtime, cancels prompts, and re-covers future/imminent gaps."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    validate_membership_server(server_id=server_id, membership=membership)
    if locked_rotation.server_id != server_id:
        raise ValueError(
            f"locked_rotation ({locked_rotation.server_id}, {locked_rotation.id}) does not match server ({server_id})"
        )
    if locked_rotation.status is not RotationStatus.RUNNING:
        raise ValueError("vacate_blocks_in_uow requires a running rotation")
    now = spec.now_utc
    current_block = floor_30m(ts=now)
    for block in spec.blocks_to_vacate:
        if block.server_id != server_id or block.rotation_id != locked_rotation.id:
            raise ValueError("Every block in blocks_to_vacate must belong to locked_rotation and server_id")
        block_start = ensure_utc_datetime(block.block_start_utc)
        if block_start < current_block:
            raise ValueError("blocks_to_vacate must not contain historical blocks before the current block")
        if (
            spec.playtime_end_reason is None
            and block_start == current_block
            and block.state is not RotationBlockState.UNCONFIRMED
        ):
            raise ValueError("playtime_end_reason is required when vacating an active current block")

    if not spec.blocks_to_vacate:
        return VacateBlocksResult(rotation=locked_rotation)

    auto_start = compute_auto_schedule_start_utc(now_utc=now)

    # Phase 1: Delete discrete blocks grouped by slot and use only actually deleted rows downstream.
    starts_by_slot: dict[UUID, list[datetime]] = {}
    for block in spec.blocks_to_vacate:
        starts_by_slot.setdefault(block.slot_id, []).append(ensure_utc_datetime(block.block_start_utc))

    vacated_blocks_list: list[RotationBlockRecord] = []
    for slot_id in sorted(starts_by_slot):
        deleted = await uow.schedule.delete_blocks(
            DeleteBlocksInput(
                rotation_id=locked_rotation.id,
                server_id=server_id,
                slot_id=slot_id,
                block_starts_utc=tuple(dict.fromkeys(starts_by_slot[slot_id])),
            )
        )
        vacated_blocks_list.extend(deleted)

    if not vacated_blocks_list:
        return VacateBlocksResult(rotation=locked_rotation)
    vacated_blocks_list.sort(key=lambda item: (item.block_start_utc, item.slot_id))
    vacated_blocks = tuple(vacated_blocks_list)

    # Phase 2: Close active playtime sessions only for actually deleted current-block rows.
    closed_sessions: list[RotationPlaytimeSessionRecord] = []
    deleted_current_pairs = {
        (block.slot_id, block.user_id)
        for block in vacated_blocks
        if ensure_utc_datetime(block.block_start_utc) == current_block
    }
    if spec.playtime_end_reason is not None and deleted_current_pairs:
        active_sessions = await uow.playtime.list_active_for_rotation(rotation_id=locked_rotation.id)
        for session in active_sessions:
            if session.slot_id is not None and (session.slot_id, session.user_id) in deleted_current_pairs:
                closed = await close_playtime_session_in_uow(
                    uow=uow,
                    session=session,
                    ended_at=now,
                    end_reason=spec.playtime_end_reason,
                )
                closed_sessions.append(closed)

    # Phase 3: Cancel active check-ins overlapping any vacated block for the same (slot_id, user_id).
    cancelled_checkin_ids: list[UUID] = []
    cancelled_checkin_message_ids: list[int] = []
    remaining_active_checkins: list[RotationCheckinRecord] = []
    active_checkins = await uow.checkins.list_active_for_rotation(rotation_id=locked_rotation.id)
    for checkin in active_checkins:
        shift_start = ensure_utc_datetime(checkin.shift_start_utc)
        shift_end = ensure_utc_datetime(checkin.shift_end_utc)
        overlaps = any(
            block.slot_id == checkin.slot_id
            and block.user_id == checkin.user_id
            and shift_start <= ensure_utc_datetime(block.block_start_utc) < shift_end
            for block in vacated_blocks
        )
        if overlaps:
            resolved = await uow.checkins.resolve(
                ResolveCheckinInput(
                    checkin_id=checkin.id,
                    status=RotationCheckinStatus.CANCELLED,
                    resolved_at=now,
                )
            )
            cancelled_checkin_ids.append(resolved.id)
            if checkin.message_id is not None:
                cancelled_checkin_message_ids.append(checkin.message_id)
        else:
            remaining_active_checkins.append(checkin)

    # Phase 4: Cancel active holder-backed fill requests overlapping vacated blocks.
    cancelled_fill_ids: list[UUID] = []
    cancelled_fill_message_ids: list[int] = []
    cancelled_holder_fills: list[RotationFillRequestRecord] = []
    active_fills = await uow.fills.list_active_for_rotation(rotation_id=locked_rotation.id)
    for fill in active_fills:
        if fill.holder_user_id is None:
            continue
        gap_start = ensure_utc_datetime(fill.gap_start_utc)
        gap_end = ensure_utc_datetime(fill.gap_end_utc)
        overlaps = any(
            block.slot_id == fill.slot_id
            and block.user_id == fill.holder_user_id
            and gap_start <= ensure_utc_datetime(block.block_start_utc) < gap_end
            for block in vacated_blocks
        )
        if overlaps:
            closed_fill = await uow.fills.close(
                CloseFillRequestInput(
                    fill_request_id=fill.id,
                    status=RotationFillStatus.CANCELLED,
                    curr_time=now,
                )
            )
            cancelled_fill_ids.append(closed_fill.id)
            cancelled_holder_fills.append(fill)
            if fill.prompt_message_id is not None:
                cancelled_fill_message_ids.append(fill.prompt_message_id)

    # Phase 5: Record per-block opt-outs before ranking partial fills or running auto-scheduling
    # so every downstream candidate ranking sees authoritative opt-outs.
    recorded_opt_out_count = 0
    if spec.opt_out_reason is not None:
        opt_out_keys: dict[tuple[int, datetime], RotationOptOutWrite] = {}
        for block in vacated_blocks:
            block_start = ensure_utc_datetime(block.block_start_utc)
            key = (block.user_id, block_start)
            opt_out_keys.setdefault(
                key,
                RotationOptOutWrite(
                    rotation_id=locked_rotation.id,
                    user_id=block.user_id,
                    block_start_utc=block_start,
                    reason=spec.opt_out_reason,
                ),
            )
        recorded_opt_out_count = await uow.schedule.record_opt_outs(
            RecordOptOutsInput(
                opt_outs=tuple(opt_out_keys.values()),
                curr_time=now,
            )
        )

    # Phase 6: Reconcile any unvacated NEEDS_COVER blocks left behind by partially vacated cover windows.
    all_fill_excluded_user_ids = spec.excluded_user_ids | spec.fill_excluded_user_ids
    opened_fills_list: list[OpenedFillRequest] = []
    effect_groups: list[Sequence[NonChannelPostCommitEffect]] = []
    shrunken_fills, shrunken_wakes = await reconcile_partial_holder_fills_in_uow(
        uow=uow,
        server_id=server_id,
        locked_rotation=locked_rotation,
        cancelled_holder_fills=cancelled_holder_fills,
        vacated_blocks=vacated_blocks,
        current_block=current_block,
        now_utc=now,
        open_imminent_fills=spec.open_imminent_fills,
        excluded_user_ids=all_fill_excluded_user_ids,
        membership=membership,
        candidate_loader=candidate_loader,
        preloaded_candidates=preloaded_candidates,
        use_cache=use_cache,
    )
    opened_fills_list.extend(shrunken_fills)
    if shrunken_wakes:
        effect_groups.append(shrunken_wakes)

    # Phase 7: Auto-schedule future vacated blocks (> 15m from now).
    updated_rotation = locked_rotation
    fill_result: ScheduleFillResult | None = None
    has_future_vacated = any(ensure_utc_datetime(block.block_start_utc) >= auto_start for block in vacated_blocks)
    if spec.reschedule_future and has_future_vacated:
        fill_result = await fill_open_blocks_in_uow(
            uow=uow,
            server_id=server_id,
            rotation_id=locked_rotation.id,
            now_utc=now,
            locked_rotation=locked_rotation,
            excluded_user_ids=spec.excluded_user_ids,
            membership=membership,
            candidate_loader=candidate_loader,
            preloaded_candidates=preloaded_candidates,
            use_cache=use_cache,
        )
        if fill_result is not None:
            updated_rotation = fill_result.rotation
            effect_groups.append(fill_result.effects)

    # Phase 8: Open imminent OPEN fills for vacated active/imminent blocks (<= 15m from now).
    imminent_slot_ids = tuple(
        dict.fromkeys(
            block.slot_id
            for block in vacated_blocks
            if current_block <= ensure_utc_datetime(block.block_start_utc) < auto_start
        )
    )
    has_imminent_open_gaps = False
    if imminent_slot_ids and spec.open_imminent_fills:
        assert spec.fill_reason is not None
        # Exclude both explicit callers' exclusions and every user whose imminent block was
        # just vacated on that slot so they are not pinged to cover the gap they just opened.
        excluded_by_slot: dict[UUID, set[int]] = {
            slot_id: set(all_fill_excluded_user_ids) for slot_id in imminent_slot_ids
        }
        for block in vacated_blocks:
            block_start = ensure_utc_datetime(block.block_start_utc)
            if current_block <= block_start < auto_start and block.slot_id in excluded_by_slot:
                excluded_by_slot[block.slot_id].add(block.user_id)
        open_result = await open_imminent_open_fills_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=updated_rotation,
            slot_ids=imminent_slot_ids,
            reason=spec.fill_reason,
            now_utc=now,
            requested_by_user_id=spec.requested_by_user_id,
            excluded_user_ids_by_slot=excluded_by_slot,
            unsent_ping_user_ids_by_fill=spec.unsent_ping_user_ids_by_fill,
            membership=membership,
            candidate_loader=candidate_loader,
            preloaded_candidates=preloaded_candidates,
            use_cache=use_cache,
        )
        opened_fills_list.extend(open_result.opened_fills)
        cancelled_fill_ids.extend(open_result.cancelled_fill_ids)
        cancelled_fill_message_ids.extend(open_result.cancelled_fill_message_ids)
        has_imminent_open_gaps = open_result.has_imminent_open_gaps
        effect_groups.append(open_result.effects)
    elif imminent_slot_ids and updated_rotation.horizon_end_utc is not None:
        imminent_end = min(auto_start, ensure_utc_datetime(updated_rotation.horizon_end_utc))
        has_imminent_open_gaps = any(
            current_block <= ensure_utc_datetime(block.block_start_utc) < imminent_end for block in vacated_blocks
        )

    # Phase 9: Emit CHECKIN_DUE / PLAYTIME_BOUNDARY wakes if trimming/cancelling exposed a remaining
    # unconfirmed shift head or confirmed/cover stint boundary, and ensure sticky refresh when imminent
    # blocks changed, holder-backed fills closed, or a still-open vacated future block extended an OPEN span.
    affected_slot_ids = {block.slot_id for block in vacated_blocks}
    extends_imminent_gap = False
    horizon_end = (
        ensure_utc_datetime(updated_rotation.horizon_end_utc)
        if updated_rotation.horizon_end_utc is not None
        else current_block + MAX_SHIFT_SPAN
    )
    if horizon_end > current_block:
        remaining_blocks = await uow.schedule.get_blocks(
            GetBlocksInput(
                rotation_id=updated_rotation.id,
                server_id=server_id,
                start_utc=current_block,
                end_utc=horizon_end,
            )
        )
        extends_imminent_gap = _has_vacated_future_block_extending_imminent_gap(
            vacated_blocks=vacated_blocks,
            remaining_blocks=remaining_blocks,
            current_block=current_block,
            auto_start=auto_start,
            horizon_end=horizon_end,
        )
        exposed_checkin_wake = _find_exposed_checkin_wake(
            remaining_blocks=remaining_blocks,
            affected_slot_ids=affected_slot_ids,
            active_checkins=remaining_active_checkins,
            current_block=current_block,
            rotation_id=updated_rotation.id,
        )
        exposed_playtime_wake = _find_exposed_playtime_boundary_wake(
            remaining_blocks=remaining_blocks,
            affected_slot_ids=affected_slot_ids,
            current_block=current_block,
            rotation_id=updated_rotation.id,
        )
        _append_earlier_wake(effect_groups=effect_groups, candidate=exposed_checkin_wake)
        _append_earlier_wake(effect_groups=effect_groups, candidate=exposed_playtime_wake)

    if imminent_slot_ids or cancelled_fill_ids or extends_imminent_gap:
        effect_groups.append(
            (
                StickyBoardEffect(
                    server_id=server_id,
                    channel_id=updated_rotation.channel_id,
                    rotation_id=updated_rotation.id,
                ),
            )
        )

    return VacateBlocksResult(
        rotation=updated_rotation,
        vacated_blocks=vacated_blocks,
        closed_sessions=tuple(closed_sessions),
        cancelled_checkin_ids=tuple(dict.fromkeys(cancelled_checkin_ids)),
        cancelled_checkin_message_ids=tuple(dict.fromkeys(cancelled_checkin_message_ids)),
        cancelled_fill_ids=tuple(dict.fromkeys(cancelled_fill_ids)),
        cancelled_fill_message_ids=tuple(dict.fromkeys(cancelled_fill_message_ids)),
        recorded_opt_out_count=recorded_opt_out_count,
        fill_result=fill_result,
        opened_fills=tuple(opened_fills_list),
        has_imminent_open_gaps=has_imminent_open_gaps,
        effects=merge_post_commit_effects(*effect_groups),
    )
