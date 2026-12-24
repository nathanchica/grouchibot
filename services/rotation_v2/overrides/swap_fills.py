"""Fill lifecycle and cover-migration steps for running-state rotation v2 slot swaps."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final
from uuid import UUID

from data.common.validators import ensure_utc_datetime
from data.rotation_v2.constants import (
    RotationBlockState,
    RotationFillReason,
    RotationFillStatus,
    RotationWakeKind,
)
from data.rotation_v2.grid import BLOCK_STEP
from data.rotation_v2.protocols import RotationUnitOfWork
from data.rotation_v2.types import (
    RotationBlockRecord,
    RotationFillRequestRecord,
    RotationRecord,
    RotationSlotRecord,
)
from data.rotation_v2.validators import CloseFillRequestInput, UpdateBlocksStateInput
from services.rotation_v2.constants import CHECKIN_LEAD_MINUTES
from services.rotation_v2.effects import NonChannelPostCommitEffect, SchedulerWakeEffect
from services.rotation_v2.eligibility import (
    LoadedSchedulingCandidates,
    SchedulingCandidateLoaderProtocol,
    ServerMembershipSnapshot,
)
from services.rotation_v2.fills import (
    FillRankingTarget,
    OpenedFillRequest,
    create_and_ping_fill_request_in_uow,
    open_imminent_open_fills_in_uow,
    rank_fill_candidates_batch_in_uow,
)
from services.rotation_v2.grid import iter_30m_blocks, resolve_fill_ping_target_block
from services.rotation_v2.overrides.common import has_open_imminent_block
from services.rotation_v2.overrides.swap_helpers import LoadedSwapState
from services.rotation_v2.shift_helpers import revert_returning_tail_to_unconfirmed_in_uow

_CHECKIN_LEAD_DELTA: Final[timedelta] = timedelta(minutes=CHECKIN_LEAD_MINUTES)


@dataclass(frozen=True, slots=True)
class ClosedSwapFills:
    """Fills closed during a swap along with cover searches to migrate and open fills to carry forward."""

    closed_fill_ids: tuple[UUID, ...]
    closed_fill_message_ids: tuple[int, ...]
    captured_cover_fills: Mapping[tuple[UUID, int], RotationFillRequestRecord]
    matched_open_fills_by_slot: Mapping[UUID, tuple[RotationFillRequestRecord, ...]]


@dataclass(frozen=True, slots=True)
class OpenedSwapImminentFills:
    """Imminent OPEN fills opened after a swap plus any stale OPEN fills cancelled while merging."""

    opened_fills: tuple[OpenedFillRequest, ...]
    cancelled_fill_ids: tuple[UUID, ...]
    cancelled_fill_message_ids: tuple[int, ...]
    effects: tuple[NonChannelPostCommitEffect, ...]


@dataclass(frozen=True, slots=True)
class _PendingMigratedCover:
    old_fill: RotationFillRequestRecord
    dest_slot: RotationSlotRecord
    dest_team_name: str
    holder_user_id: int
    gap_end_utc: datetime
    target_block_utc: datetime | None
    carry_pinged_user_ids: tuple[int, ...]


async def _clear_orphaned_needs_cover_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    locked_rotation: RotationRecord,
    src_slot_id: UUID,
    src_map: dict[datetime, RotationBlockRecord],
    holder_user_id: int,
    old_fill: RotationFillRequestRecord,
    current_block: datetime,
    auto_start: datetime,
    now_utc: datetime,
) -> tuple[tuple[RotationBlockRecord, ...], list[NonChannelPostCommitEffect]]:
    """Clears NEEDS_COVER blocks left stranded on a source slot after a stint-reset boundary split."""
    effect_groups: list[NonChannelPostCommitEffect] = []
    reverted_tails: list[RotationBlockRecord] = []
    orphan_start = max(current_block, ensure_utc_datetime(old_fill.gap_start_utc))
    orphan_end = ensure_utc_datetime(old_fill.gap_end_utc)
    if orphan_start >= orphan_end:
        return (), effect_groups

    orphan_imminent: list[datetime] = []
    orphan_future: list[datetime] = []
    for tick in iter_30m_blocks(start_utc=orphan_start, end_utc=orphan_end):
        remaining = src_map.get(tick)
        if (
            remaining is not None
            and remaining.user_id == holder_user_id
            and remaining.state is RotationBlockState.NEEDS_COVER
        ):
            if tick < auto_start:
                orphan_imminent.append(tick)
            else:
                orphan_future.append(tick)

    # Update src_map in place for each bucket so later imminent-fill checks see the cleared states.
    update_buckets = (
        (orphan_imminent, RotationBlockState.CONFIRMED, RotationWakeKind.PLAYTIME_BOUNDARY, timedelta()),
        (orphan_future, RotationBlockState.UNCONFIRMED, RotationWakeKind.CHECKIN_DUE, -_CHECKIN_LEAD_DELTA),
    )
    for ticks, new_state, wake_kind, wake_offset in update_buckets:
        if not ticks:
            continue
        updated_rows = await uow.schedule.update_blocks_state(
            UpdateBlocksStateInput(
                rotation_id=locked_rotation.id,
                server_id=server_id,
                slot_id=src_slot_id,
                block_starts_utc=tuple(ticks),
                new_state=new_state,
                curr_time=now_utc,
            )
        )
        for row in updated_rows:
            src_map[ensure_utc_datetime(row.block_start_utc)] = row
        effect_groups.append(
            SchedulerWakeEffect(
                wake_kind=wake_kind,
                wake_at_utc=ticks[0] + wake_offset,
                rotation_id=locked_rotation.id,
            )
        )

    # Whenever any future stranded NEEDS_COVER block was reverted to UNCONFIRMED (even if an earlier
    # stranded block was imminent), also revert any contiguous CONFIRMED returning tail right behind
    # it so it cannot auto-start without check-in.
    if orphan_future:
        tail_updated, tail_wakes = await revert_returning_tail_to_unconfirmed_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=locked_rotation,
            slot_id=src_slot_id,
            user_id=holder_user_id,
            tail_start_utc=orphan_future[-1] + BLOCK_STEP,
            now_utc=now_utc,
        )
        for row in tail_updated:
            src_map[ensure_utc_datetime(row.block_start_utc)] = row
        reverted_tails.extend(tail_updated)
        effect_groups.extend(tail_wakes)

    return tuple(reverted_tails), effect_groups


async def close_fills_for_swap_in_uow(
    *,
    uow: RotationUnitOfWork,
    state: LoadedSwapState,
) -> ClosedSwapFills:
    """Closes active fills on both slots and captures holder-backed NEEDS_COVER searches to migrate."""
    affected_end = state.affected_end_utc
    side_a = state.side_a
    side_b = state.side_b
    # Pair each swapped slot with its counterpart so holder and overlap checks stay symmetric.
    side_pairs_by_slot_id = {
        side_a.slot.id: (side_a, side_b),
        side_b.slot.id: (side_b, side_a),
    }
    active_fills = await uow.fills.list_active_for_rotation(rotation_id=state.rotation.id)
    closed_fill_ids: list[UUID] = []
    closed_fill_msg_ids: list[int] = []
    captured_cover_fills: dict[tuple[UUID, int], RotationFillRequestRecord] = {}
    matched_open_fills_by_slot: dict[UUID, list[RotationFillRequestRecord]] = {}

    for fill in active_fills:
        if fill.status is not RotationFillStatus.ACTIVE:
            continue
        slot_pair = side_pairs_by_slot_id.get(fill.slot_id)
        if slot_pair is None:
            continue
        slot_side, other_side = slot_pair
        fill_start = ensure_utc_datetime(fill.gap_start_utc)
        fill_end = ensure_utc_datetime(fill.gap_end_utc)
        is_expired = fill_end <= state.now_utc
        if fill.holder_user_id is not None:
            is_holder = fill.holder_user_id == slot_side.holder_user_id
            receives_incoming_holder = bool(other_side.moved_blocks)
            # Close expired or foreign active holder fills on slots receiving a moved holder so
            # uq_rotation_fill_requests_active_slot_holder never rejects cover migration.
            if is_expired or is_holder or receives_incoming_holder:
                close_status = RotationFillStatus.EXPIRED if is_expired else RotationFillStatus.CANCELLED
                closed_fill = await uow.fills.close(
                    CloseFillRequestInput(
                        fill_request_id=fill.id,
                        status=close_status,
                        curr_time=state.now_utc,
                    )
                )
                closed_fill_ids.append(closed_fill.id)
                if fill.prompt_message_id is not None:
                    closed_fill_msg_ids.append(fill.prompt_message_id)
                if is_holder and not is_expired:
                    captured_cover_fills[(fill.slot_id, fill.holder_user_id)] = fill
        elif is_expired:
            closed_fill = await uow.fills.close(
                CloseFillRequestInput(
                    fill_request_id=fill.id,
                    status=RotationFillStatus.EXPIRED,
                    curr_time=state.now_utc,
                )
            )
            closed_fill_ids.append(closed_fill.id)
            if fill.prompt_message_id is not None:
                closed_fill_msg_ids.append(fill.prompt_message_id)
        elif fill_start < affected_end and fill_end > state.current_block_utc:
            # Mark an open fill as FILLED if the incoming holder moves onto that slot, otherwise CANCELLED.
            dest_got_holder = bool(other_side.moved_blocks)
            closed_fill = await uow.fills.close(
                CloseFillRequestInput(
                    fill_request_id=fill.id,
                    status=RotationFillStatus.FILLED if dest_got_holder else RotationFillStatus.CANCELLED,
                    curr_time=state.now_utc,
                )
            )
            closed_fill_ids.append(closed_fill.id)
            if fill.prompt_message_id is not None:
                closed_fill_msg_ids.append(fill.prompt_message_id)
            matched_open_fills_by_slot.setdefault(fill.slot_id, []).append(fill)

    return ClosedSwapFills(
        closed_fill_ids=tuple(dict.fromkeys(closed_fill_ids)),
        closed_fill_message_ids=tuple(dict.fromkeys(closed_fill_msg_ids)),
        captured_cover_fills=captured_cover_fills,
        matched_open_fills_by_slot={slot_id: tuple(fills) for slot_id, fills in matched_open_fills_by_slot.items()},
    )


async def migrate_cover_fills_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    state: LoadedSwapState,
    captured_cover_fills: Mapping[tuple[UUID, int], RotationFillRequestRecord],
    membership: ServerMembershipSnapshot | None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None,
    scoped_preload: LoadedSchedulingCandidates | None,
    use_cache: bool,
) -> tuple[tuple[OpenedFillRequest, ...], tuple[RotationBlockRecord, ...], tuple[NonChannelPostCommitEffect, ...]]:
    """Migrates active NEEDS_COVER searches onto destination slots and clears stranded source blocks."""
    effect_groups: list[NonChannelPostCommitEffect] = []
    reverted_tails: list[RotationBlockRecord] = []
    pending_migrations: list[_PendingMigratedCover] = []
    side_a = state.side_a
    side_b = state.side_b

    for src_side, dest_side in ((side_a, side_b), (side_b, side_a)):
        uid = src_side.holder_user_id
        if uid is None or not src_side.moved_blocks:
            continue
        old_fill = captured_cover_fills.get((src_side.slot.id, uid))
        if old_fill is None:
            continue
        # Clear any un-moved NEEDS_COVER blocks left behind when moved_blocks stopped at starts_new_stint.
        orphan_reverted, orphan_effects = await _clear_orphaned_needs_cover_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=state.rotation,
            src_slot_id=src_side.slot.id,
            src_map=src_side.blocks_by_start,
            holder_user_id=uid,
            old_fill=old_fill,
            current_block=state.current_block_utc,
            auto_start=state.auto_start_utc,
            now_utc=state.now_utc,
        )
        reverted_tails.extend(orphan_reverted)
        effect_groups.extend(orphan_effects)

        moved_cover_head: list[RotationBlockRecord] = []
        for block in src_side.moved_blocks:
            if block.state is not RotationBlockState.NEEDS_COVER:
                break
            moved_cover_head.append(block)
        if not moved_cover_head:
            continue
        cover_end = ensure_utc_datetime(moved_cover_head[-1].block_start_utc) + BLOCK_STEP
        target_block = resolve_fill_ping_target_block(
            gap_start_utc=state.current_block_utc,
            gap_end_utc=cover_end,
            now_utc=state.now_utc,
        )
        carry_pinged: tuple[int, ...] = (
            tuple(dict.fromkeys(old_fill.pinged_user_ids))
            if target_block is not None and target_block == ensure_utc_datetime(old_fill.current_target_block_utc)
            else ()
        )
        pending_migrations.append(
            _PendingMigratedCover(
                old_fill=old_fill,
                dest_slot=dest_side.slot,
                dest_team_name=dest_side.team.name,
                holder_user_id=uid,
                gap_end_utc=cover_end,
                target_block_utc=target_block,
                carry_pinged_user_ids=carry_pinged,
            )
        )

    migrated_fills: list[OpenedFillRequest] = []
    if not pending_migrations:
        return (), tuple(reverted_tails), tuple(effect_groups)

    ranking_targets = [
        FillRankingTarget(
            slot_id=plan.dest_slot.id,
            target_block_utc=plan.target_block_utc,
            holder_user_id=plan.holder_user_id,
            already_pinged_user_ids=frozenset(plan.carry_pinged_user_ids),
        )
        for plan in pending_migrations
        if plan.target_block_utc is not None
    ]
    rankings = (
        await rank_fill_candidates_batch_in_uow(
            uow=uow,
            server_id=server_id,
            rotation_id=state.rotation.id,
            targets=ranking_targets,
            now_utc=state.now_utc,
            membership=membership,
            candidate_loader=candidate_loader,
            preloaded_candidates=scoped_preload,
            use_cache=use_cache,
        )
        if ranking_targets
        else {}
    )
    for plan in pending_migrations:
        ranking = (
            rankings.get((plan.dest_slot.id, plan.target_block_utc)) if plan.target_block_utc is not None else None
        )
        opened, wakes = await create_and_ping_fill_request_in_uow(
            uow=uow,
            rotation_id=state.rotation.id,
            slot=plan.dest_slot,
            team_name=plan.dest_team_name,
            reason=plan.old_fill.reason,
            gap_start_utc=state.current_block_utc,
            gap_end_utc=plan.gap_end_utc,
            current_target_block_utc=plan.target_block_utc or state.current_block_utc,
            ranking=ranking,
            now_utc=state.now_utc,
            holder_user_id=plan.holder_user_id,
            requested_by_user_id=plan.old_fill.requested_by_user_id,
            carry_pinged_user_ids=plan.carry_pinged_user_ids,
        )
        migrated_fills.append(opened)
        effect_groups.extend(wakes)
    return tuple(migrated_fills), tuple(reverted_tails), tuple(effect_groups)


async def open_imminent_fills_after_swap_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    updated_rotation: RotationRecord,
    actor_user_id: int,
    state: LoadedSwapState,
    matched_open_fills_by_slot: Mapping[UUID, Sequence[RotationFillRequestRecord]],
    membership: ServerMembershipSnapshot | None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None,
    scoped_preload: LoadedSchedulingCandidates | None,
    use_cache: bool,
) -> OpenedSwapImminentFills:
    """Opens imminent OPEN fills for any leftover uncovered blocks within the 15-minute window."""
    opened_fills_list: list[OpenedFillRequest] = []
    cancelled_fill_ids: list[UUID] = []
    cancelled_fill_msg_ids: list[int] = []
    effect_groups: list[NonChannelPostCommitEffect] = []

    for side in (state.side_a, state.side_b):
        if not has_open_imminent_block(
            slot_map=side.blocks_by_start,
            current_block=state.current_block_utc,
            imminent_end=state.imminent_end_utc,
        ):
            continue
        prior_open = sorted(
            matched_open_fills_by_slot.get(side.slot.id, ()),
            key=lambda item: ensure_utc_datetime(item.gap_start_utc),
        )
        fill_reason = prior_open[0].reason if prior_open else RotationFillReason.SLOT_UNASSIGNED
        req_by = prior_open[0].requested_by_user_id if prior_open else actor_user_id
        # Only exclude the pre-swap holder when their slot actually became open at current_block
        # (a one-sided move), not when both holders swapped and stayed free for a later open block.
        excluded = (
            frozenset({side.holder_user_id})
            if side.holder_user_id is not None and state.current_block_utc not in side.blocks_by_start
            else None
        )
        open_res = await open_imminent_open_fills_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=updated_rotation,
            slot_ids=(side.slot.id,),
            reason=fill_reason,
            now_utc=state.now_utc,
            requested_by_user_id=req_by,
            excluded_user_ids_by_slot={side.slot.id: excluded} if excluded is not None else None,
            carry_pinged_fills=prior_open,
            membership=membership,
            candidate_loader=candidate_loader,
            preloaded_candidates=scoped_preload,
            use_cache=use_cache,
        )
        opened_fills_list.extend(open_res.opened_fills)
        cancelled_fill_ids.extend(open_res.cancelled_fill_ids)
        cancelled_fill_msg_ids.extend(open_res.cancelled_fill_message_ids)
        effect_groups.extend(open_res.effects)
    return OpenedSwapImminentFills(
        opened_fills=tuple(opened_fills_list),
        cancelled_fill_ids=tuple(dict.fromkeys(cancelled_fill_ids)),
        cancelled_fill_message_ids=tuple(dict.fromkeys(cancelled_fill_msg_ids)),
        effects=tuple(effect_groups),
    )
