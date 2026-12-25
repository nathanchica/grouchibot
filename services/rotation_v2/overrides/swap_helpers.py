"""Helper DTOs and transactional steps for running-state rotation v2 slot swaps."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from data.common.validators import ensure_utc_datetime
from data.rotation_v2.constants import (
    RotationBlockSource,
    RotationBlockState,
    RotationCheckinStatus,
    RotationPlaytimeEndReason,
    RotationStatus,
    RotationWakeKind,
)
from data.rotation_v2.errors import (
    RotationExclusivityConflictKind,
    RotationPlaytimeSessionConflictError,
)
from data.rotation_v2.grid import BLOCK_STEP, floor_30m
from data.rotation_v2.protocols import RotationUnitOfWork
from data.rotation_v2.types import (
    RotationBlockRecord,
    RotationPlaytimeSessionRecord,
    RotationRecord,
    RotationSlotRecord,
    RotationTeamRecord,
)
from data.rotation_v2.validators import (
    DeleteBlocksInput,
    GetBlocksInput,
    ResolveCheckinInput,
    RotationBlockWrite,
    UpsertBlocksInput,
)
from services.rotation_v2.common import (
    RotationActor,
    RotationRef,
    SlotRef,
    TeamRef,
    ensure_leader_or_admin_in_uow,
    resolve_rotation_in_uow,
    resolve_slot_from_lists,
)
from services.rotation_v2.constants import MAX_SHIFT_BLOCKS, MAX_SHIFT_DURATION_HOURS
from services.rotation_v2.effects import (
    NonChannelPostCommitEffect,
    SchedulerWakeEffect,
    StickyBoardEffect,
)
from services.rotation_v2.errors import RotationV2ServiceError
from services.rotation_v2.grid import (
    compute_auto_schedule_start_utc,
    compute_lookback_start_utc,
    count_following_stint_blocks,
    count_preceding_stint_blocks,
    iter_30m_blocks,
)
from services.rotation_v2.overrides.common import DisplacedShiftSpan, group_block_spans
from services.rotation_v2.playtime import (
    close_playtime_session_in_uow,
    start_playtime_session_in_uow,
)
from services.rotation_v2.shift_helpers import (
    close_stale_session_at_continuity_end_in_uow,
    find_earliest_stint_end,
    revert_returning_tail_to_unconfirmed_in_uow,
    walk_contiguous_user_shift_blocks,
)


@dataclass(frozen=True, slots=True)
class SwapSideState:
    """Live schedule snapshot and active moving stint for one side of a slot swap."""

    team: RotationTeamRecord
    slot: RotationSlotRecord
    # Mutated in place as blocks are deleted, upserted, or cleared so later steps see live state without re-querying.
    blocks_by_start: dict[datetime, RotationBlockRecord]
    holder_user_id: int | None
    moved_blocks: tuple[RotationBlockRecord, ...]
    end_utc: datetime


@dataclass(frozen=True, slots=True)
class LoadedSwapState:
    """Validated rotation context, time boundaries, and both slot snapshots for a swap."""

    rotation: RotationRecord
    now_utc: datetime
    current_block_utc: datetime
    lookback_start_utc: datetime
    auto_start_utc: datetime
    horizon_end_utc: datetime
    imminent_end_utc: datetime
    slot_meta: Mapping[UUID, tuple[str, RotationSlotRecord]]
    side_a: SwapSideState
    side_b: SwapSideState

    @property
    def affected_end_utc(self) -> datetime:
        """Latest block boundary touched by either slot's moved stint."""
        return max(self.side_a.end_utc, self.side_b.end_utc)


@dataclass(frozen=True, slots=True)
class SwapDisplacementPlan:
    """Third-party blocks overwritten by the swap and any returning-tail owners to revert."""

    displaced_a: tuple[RotationBlockRecord, ...]
    displaced_b: tuple[RotationBlockRecord, ...]
    displaced_blocks: tuple[RotationBlockRecord, ...]
    displaced_spans: tuple[DisplacedShiftSpan, ...]
    tail_user_id_a: int | None
    tail_user_id_b: int | None


@dataclass(frozen=True, slots=True)
class StartedSwapSessions:
    """New playtime sessions started on destination slots and any slots deferred due to another active session."""

    started_sessions: tuple[RotationPlaytimeSessionRecord, ...]
    deferred_conflict_slot_ids: tuple[UUID, ...]
    effects: tuple[NonChannelPostCommitEffect, ...]


def _normalize_swapped_block_source(
    *,
    source: RotationBlockSource,
    state: RotationBlockState,
) -> RotationBlockSource:
    """Maps reverted `CLAIM`/`SEED` + `UNCONFIRMED` tail blocks to `MANUAL` for `RotationBlockWrite`."""
    if source in (RotationBlockSource.CLAIM, RotationBlockSource.SEED) and state is RotationBlockState.UNCONFIRMED:
        return RotationBlockSource.MANUAL
    return source


def _build_swap_side(
    *,
    team: RotationTeamRecord,
    slot: RotationSlotRecord,
    blocks: Sequence[RotationBlockRecord],
    current_block_utc: datetime,
) -> SwapSideState:
    """Builds a side's live block map and walks its active holder's contiguous moving stint."""
    blocks_by_start = {ensure_utc_datetime(block.block_start_utc): block for block in blocks}
    curr_block = blocks_by_start.get(current_block_utc)
    # An unconfirmed block at the current tick does not count as an active holder.
    holder_user_id = (
        curr_block.user_id
        if curr_block is not None and curr_block.state is not RotationBlockState.UNCONFIRMED
        else None
    )
    moved_blocks = (
        walk_contiguous_user_shift_blocks(
            blocks_by_start=blocks_by_start,
            user_id=holder_user_id,
            start_utc=current_block_utc,
            allowed_states=None,
            max_blocks=MAX_SHIFT_BLOCKS,
            stop_on_new_stint=True,
        )
        if holder_user_id is not None
        else ()
    )
    end_utc = ensure_utc_datetime(moved_blocks[-1].block_start_utc) + BLOCK_STEP if moved_blocks else current_block_utc
    return SwapSideState(
        team=team,
        slot=slot,
        blocks_by_start=blocks_by_start,
        holder_user_id=holder_user_id,
        moved_blocks=tuple(moved_blocks),
        end_utc=end_utc,
    )


def _collect_displaced_for_slot(
    *,
    target_side: SwapSideState,
    incoming_side: SwapSideState,
    current_block_utc: datetime,
) -> tuple[tuple[RotationBlockRecord, ...], int | None]:
    """Finds third-party blocks overwritten on `target_side` and the owner at the final overwritten tick."""
    if not incoming_side.moved_blocks:
        return (), None

    displaced: list[RotationBlockRecord] = []
    for tick in iter_30m_blocks(start_utc=current_block_utc, end_utc=incoming_side.end_utc):
        existing = target_side.blocks_by_start.get(tick)
        # Skip the target side's own moving holder blocks; everything else in the incoming window is displaced.
        if existing is not None and (tick >= target_side.end_utc or existing.user_id != target_side.holder_user_id):
            displaced.append(existing)

    # iter_30m_blocks yields ticks in ascending order ending at incoming_side.end_utc - BLOCK_STEP,
    # so the last displaced entry identifies any owner who may have a detached returning tail after it.
    last_tick = incoming_side.end_utc - BLOCK_STEP
    tail_user_id = (
        displaced[-1].user_id if displaced and ensure_utc_datetime(displaced[-1].block_start_utc) == last_tick else None
    )
    return tuple(displaced), tail_user_id


async def load_swap_state_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    slot_a: SlotRef | str,
    slot_b: SlotRef | str,
    team_a: TeamRef | str | None,
    team_b: TeamRef | str | None,
    now_utc: datetime,
    lock: bool,
    include_lookback: bool,
) -> LoadedSwapState:
    """Loads, authorizes, and validates both slots and their active stints for a swap."""
    current_block_utc = floor_30m(ts=now_utc)
    auto_start_utc = compute_auto_schedule_start_utc(now_utc=now_utc)
    lookback_start_utc = compute_lookback_start_utc(now_utc=now_utc)

    # Resolve rotation, check permissions, and verify running status before loading structure rows.
    loaded_rotation = await resolve_rotation_in_uow(
        uow=uow,
        server_id=server_id,
        ref=rotation,
        lock=lock,
        action="slot_swap",
    )
    await ensure_leader_or_admin_in_uow(
        uow=uow,
        rotation=loaded_rotation,
        actor=actor,
        action="slot_swap",
    )
    if loaded_rotation.status is not RotationStatus.RUNNING or loaded_rotation.horizon_end_utc is None:
        raise RotationV2ServiceError.rotation_not_running(alias=loaded_rotation.alias, action="slot_swap")

    horizon_end_utc = ensure_utc_datetime(loaded_rotation.horizon_end_utc)
    imminent_end_utc = min(auto_start_utc, horizon_end_utc)

    teams = await uow.structure.list_teams(server_id=server_id, rotation_id=loaded_rotation.id)
    slots = await uow.structure.list_slots(server_id=server_id, rotation_id=loaded_rotation.id)
    teams_by_id = {item.id: item for item in teams}
    slot_meta = {item.id: (teams_by_id[item.team_id].name, item) for item in slots if item.team_id in teams_by_id}
    resolved_team_a, resolved_slot_a = resolve_slot_from_lists(
        teams=teams,
        slots=slots,
        slot=slot_a,
        team=team_a,
        alias=loaded_rotation.alias,
    )
    resolved_team_b, resolved_slot_b = resolve_slot_from_lists(
        teams=teams,
        slots=slots,
        slot=slot_b,
        team=team_b,
        alias=loaded_rotation.alias,
    )
    if resolved_slot_a.id == resolved_slot_b.id:
        raise RotationV2ServiceError.swap_same_slot(
            alias=loaded_rotation.alias,
            team_name=resolved_team_a.name,
            slot_id=resolved_slot_a.id,
            slot_name=resolved_slot_a.name,
        )

    # Precheck only reads from current_block_utc onward; the locked mutation also loads lookback history for sessions.
    fetch_start_utc = lookback_start_utc if include_lookback else current_block_utc
    loaded_sides: list[SwapSideState] = []
    for team, slot in ((resolved_team_a, resolved_slot_a), (resolved_team_b, resolved_slot_b)):
        blocks = await uow.schedule.get_blocks(
            GetBlocksInput(
                rotation_id=loaded_rotation.id,
                server_id=server_id,
                start_utc=fetch_start_utc,
                end_utc=horizon_end_utc,
                slot_id=slot.id,
            )
        )
        loaded_sides.append(
            _build_swap_side(
                team=team,
                slot=slot,
                blocks=blocks,
                current_block_utc=current_block_utc,
            )
        )
    side_a, side_b = loaded_sides
    if side_a.holder_user_id is None and side_b.holder_user_id is None:
        raise RotationV2ServiceError.swap_no_active_holder(
            alias=loaded_rotation.alias,
            slot_id=resolved_slot_a.id,
            slot_name=resolved_slot_a.name,
            team_name=resolved_team_a.name,
            second_slot_id=resolved_slot_b.id,
            second_slot_name=resolved_slot_b.name,
            second_team_name=resolved_team_b.name,
        )

    return LoadedSwapState(
        rotation=loaded_rotation,
        now_utc=now_utc,
        current_block_utc=current_block_utc,
        lookback_start_utc=lookback_start_utc,
        auto_start_utc=auto_start_utc,
        horizon_end_utc=horizon_end_utc,
        imminent_end_utc=imminent_end_utc,
        slot_meta=slot_meta,
        side_a=side_a,
        side_b=side_b,
    )


def validate_swap_duration_limits(*, state: LoadedSwapState) -> frozenset[UUID]:
    """Rejects swaps exceeding the 18-hour stint cap and returns dest slot IDs that start a fresh stint."""
    stint_reset_dest_slot_ids: set[UUID] = set()
    for src_side, dest_side in ((state.side_a, state.side_b), (state.side_b, state.side_a)):
        if src_side.holder_user_id is None or not src_side.moved_blocks:
            continue
        # If the moved head already begins a fresh stint, do not merge it with destination-side
        # preceding history. Otherwise check preceding history so swapping onto block 37 starts
        # a fresh stint counter and swapping into a partial stint cannot exceed 18 hours total.
        head_starts_new_stint = src_side.moved_blocks[0].starts_new_stint
        if head_starts_new_stint:
            preceding_blocks = 0
            starts_new_stint = True
        else:
            preceding_blocks = count_preceding_stint_blocks(
                slot_blocks_by_start=dest_side.blocks_by_start,
                user_id=src_side.holder_user_id,
                before_block_utc=state.current_block_utc,
            )
            starts_new_stint = preceding_blocks >= MAX_SHIFT_BLOCKS
        effective_preceding = 0 if starts_new_stint else preceding_blocks
        following_blocks = count_following_stint_blocks(
            slot_blocks_by_start=dest_side.blocks_by_start,
            user_id=src_side.holder_user_id,
            after_block_utc=src_side.end_utc - BLOCK_STEP,
        )
        if effective_preceding + len(src_side.moved_blocks) + following_blocks > MAX_SHIFT_BLOCKS:
            raise RotationV2ServiceError.shift_duration_exceeded(max_hours=MAX_SHIFT_DURATION_HOURS)
        if starts_new_stint:
            stint_reset_dest_slot_ids.add(dest_side.slot.id)
    return frozenset(stint_reset_dest_slot_ids)


def plan_swap_displacements(*, state: LoadedSwapState) -> SwapDisplacementPlan:
    """Collects third-party displaced blocks and returning-tail owners before any map mutation."""
    displaced_a, tail_user_id_a = _collect_displaced_for_slot(
        target_side=state.side_a,
        incoming_side=state.side_b,
        current_block_utc=state.current_block_utc,
    )
    displaced_b, tail_user_id_b = _collect_displaced_for_slot(
        target_side=state.side_b,
        incoming_side=state.side_a,
        current_block_utc=state.current_block_utc,
    )
    displaced_blocks = tuple(
        sorted(
            (*displaced_a, *displaced_b),
            key=lambda item: (item.slot_id, ensure_utc_datetime(item.block_start_utc)),
        )
    )
    displaced_spans = group_block_spans(blocks=displaced_blocks, slot_meta=state.slot_meta)
    return SwapDisplacementPlan(
        displaced_a=displaced_a,
        displaced_b=displaced_b,
        displaced_blocks=displaced_blocks,
        displaced_spans=displaced_spans,
        tail_user_id_a=tail_user_id_a,
        tail_user_id_b=tail_user_id_b,
    )


async def close_sessions_for_swap_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    state: LoadedSwapState,
) -> tuple[RotationPlaytimeSessionRecord, ...]:
    """Closes active playtime sessions on both slots and any stale sessions for swapped holders."""
    active_sessions = await uow.playtime.list_active_for_rotation(rotation_id=state.rotation.id)
    closed_sessions: list[RotationPlaytimeSessionRecord] = []
    sides_by_slot_id = {
        state.side_a.slot.id: state.side_a,
        state.side_b.slot.id: state.side_b,
    }
    swapped_holders = {uid for uid in (state.side_a.holder_user_id, state.side_b.holder_user_id) if uid is not None}

    for session in active_sessions:
        side = sides_by_slot_id.get(session.slot_id) if session.slot_id is not None else None
        if side is not None:
            # Close the active holder seamlessly as SWAPPED; close anyone else at their last continuous tick.
            if side.holder_user_id is not None and session.user_id == side.holder_user_id:
                closed_sessions.append(
                    await close_playtime_session_in_uow(
                        uow=uow,
                        session=session,
                        ended_at=state.now_utc,
                        end_reason=RotationPlaytimeEndReason.SWAPPED,
                    )
                )
            else:
                closed_sessions.append(
                    await close_stale_session_at_continuity_end_in_uow(
                        uow=uow,
                        server_id=server_id,
                        rotation_id=state.rotation.id,
                        session=session,
                        slot_map=side.blocks_by_start,
                        lookback_start=state.lookback_start_utc,
                        current_block=state.current_block_utc,
                        now_utc=state.now_utc,
                    )
                )
        elif session.user_id in swapped_holders:
            # Close stale sessions held by a swapped player on unrelated slots so starting the new session won't clash.
            closed_sessions.append(
                await close_stale_session_at_continuity_end_in_uow(
                    uow=uow,
                    server_id=server_id,
                    rotation_id=state.rotation.id,
                    session=session,
                    slot_map={},
                    lookback_start=state.lookback_start_utc,
                    current_block=state.current_block_utc,
                    now_utc=state.now_utc,
                )
            )
    return tuple(closed_sessions)


async def cancel_checkins_for_swap_in_uow(
    *,
    uow: RotationUnitOfWork,
    state: LoadedSwapState,
) -> tuple[tuple[UUID, ...], tuple[int, ...]]:
    """Cancels affected active check-ins on both slots and redundant continuation check-ins."""
    affected_end = state.affected_end_utc
    side_a = state.side_a
    side_b = state.side_b
    active_checkins = await uow.checkins.list_active_for_rotation(rotation_id=state.rotation.id)
    cancelled_checkin_ids: list[UUID] = []
    cancelled_checkin_msg_ids: list[int] = []

    for checkin in active_checkins:
        if checkin.status is not RotationCheckinStatus.PINGED:
            continue
        if checkin.slot_id not in (side_a.slot.id, side_b.slot.id):
            continue
        ci_start = ensure_utc_datetime(checkin.shift_start_utc)
        ci_end = ensure_utc_datetime(checkin.shift_end_utc)
        overlaps = ci_start < affected_end and ci_end > state.current_block_utc
        is_redundant_continuation = False
        for src_side, dest_side in ((side_a, side_b), (side_b, side_a)):
            if (
                checkin.slot_id == dest_side.slot.id
                and src_side.holder_user_id is not None
                and bool(src_side.moved_blocks)
                and src_side.moved_blocks[-1].state is not RotationBlockState.UNCONFIRMED
                and checkin.user_id == src_side.holder_user_id
                and ci_start == src_side.end_utc
            ):
                next_block = dest_side.blocks_by_start.get(src_side.end_utc)
                # Keep the prompt active if the destination block explicitly starts a new stint,
                # because playtime reconciliation does not auto-promote starts_new_stint blocks.
                if (
                    next_block is not None
                    and next_block.user_id == src_side.holder_user_id
                    and next_block.state is RotationBlockState.UNCONFIRMED
                    and not next_block.starts_new_stint
                ):
                    is_redundant_continuation = True
                    break
        if overlaps or is_redundant_continuation:
            resolved_ci = await uow.checkins.resolve(
                ResolveCheckinInput(
                    checkin_id=checkin.id,
                    status=RotationCheckinStatus.CANCELLED,
                    resolved_at=state.now_utc,
                )
            )
            cancelled_checkin_ids.append(resolved_ci.id)
            if checkin.message_id is not None:
                cancelled_checkin_msg_ids.append(checkin.message_id)

    return tuple(dict.fromkeys(cancelled_checkin_ids)), tuple(dict.fromkeys(cancelled_checkin_msg_ids))


async def apply_swap_block_writes_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    state: LoadedSwapState,
    displacement_plan: SwapDisplacementPlan,
    stint_reset_dest_slot_ids: frozenset[UUID] = frozenset(),
) -> tuple[RotationBlockRecord, ...]:
    """Deletes affected rows on both slots first, then upserts swapped blocks in one batch."""
    side_a = state.side_a
    side_b = state.side_b

    # Delete all affected/displaced rows on BOTH slots before inserting swapped rows
    # so the non-deferrable (server_id, user_id, block_start_utc) constraint never collides.
    for side, displaced in ((side_a, displacement_plan.displaced_a), (side_b, displacement_plan.displaced_b)):
        delete_starts = tuple(
            dict.fromkeys(
                (
                    *(ensure_utc_datetime(block.block_start_utc) for block in side.moved_blocks),
                    *(ensure_utc_datetime(block.block_start_utc) for block in displaced),
                )
            )
        )
        if not delete_starts:
            continue
        await uow.schedule.delete_blocks(
            DeleteBlocksInput(
                rotation_id=state.rotation.id,
                server_id=server_id,
                slot_id=side.slot.id,
                block_starts_utc=delete_starts,
            )
        )
        for tick in delete_starts:
            side.blocks_by_start.pop(tick, None)

    swapped_writes: list[RotationBlockWrite] = []
    for src_side, dest_slot_id in ((side_a, side_b.slot.id), (side_b, side_a.slot.id)):
        resets_stint = dest_slot_id in stint_reset_dest_slot_ids
        for idx, block in enumerate(src_side.moved_blocks):
            # Preserve an existing fresh-stint boundary on the moved head so the destination slot
            # never merges it back into prior history.
            swapped_writes.append(
                RotationBlockWrite(
                    slot_id=dest_slot_id,
                    block_start_utc=ensure_utc_datetime(block.block_start_utc),
                    user_id=block.user_id,
                    source=_normalize_swapped_block_source(source=block.source, state=block.state),
                    state=block.state,
                    starts_new_stint=(idx == 0 and (resets_stint or block.starts_new_stint)),
                )
            )
    written_blocks = await uow.schedule.upsert_blocks(
        UpsertBlocksInput(
            rotation_id=state.rotation.id,
            server_id=server_id,
            blocks=tuple(swapped_writes),
            curr_time=state.now_utc,
        )
    )
    # Mirror inserted rows into the live slot maps so later steps see the post-swap schedule.
    for row in written_blocks:
        if row.slot_id == side_a.slot.id:
            side_a.blocks_by_start[ensure_utc_datetime(row.block_start_utc)] = row
        elif row.slot_id == side_b.slot.id:
            side_b.blocks_by_start[ensure_utc_datetime(row.block_start_utc)] = row
    return written_blocks


async def start_sessions_for_swap_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    state: LoadedSwapState,
) -> StartedSwapSessions:
    """Starts new playtime sessions immediately on destination slots, deferring SERVER_USER conflicts."""
    started_sessions: list[RotationPlaytimeSessionRecord] = []
    deferred_conflict_slot_ids: list[UUID] = []
    effects: list[NonChannelPostCommitEffect] = []

    pending_starts = (
        (state.side_b.slot.id, state.side_a.holder_user_id),
        (state.side_a.slot.id, state.side_b.holder_user_id),
    )
    for dest_slot_id, uid in pending_starts:
        if uid is None:
            continue
        try:
            started_sessions.append(
                await start_playtime_session_in_uow(
                    uow=uow,
                    server_id=server_id,
                    rotation_id=state.rotation.id,
                    slot_id=dest_slot_id,
                    user_id=uid,
                    started_at=state.now_utc,
                    now_utc=state.now_utc,
                )
            )
        except RotationPlaytimeSessionConflictError as err:
            # If the user still has an active session in another rotation on this server, defer via wake effect.
            if err.conflict_kind is not RotationExclusivityConflictKind.SERVER_USER:
                raise
            deferred_conflict_slot_ids.append(dest_slot_id)
            effects.append(
                SchedulerWakeEffect(
                    wake_kind=RotationWakeKind.PLAYTIME_BOUNDARY,
                    wake_at_utc=state.now_utc,
                    rotation_id=state.rotation.id,
                )
            )

    return StartedSwapSessions(
        started_sessions=tuple(started_sessions),
        deferred_conflict_slot_ids=tuple(deferred_conflict_slot_ids),
        effects=tuple(effects),
    )


async def revert_displaced_tails_for_swap_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    state: LoadedSwapState,
    displacement_plan: SwapDisplacementPlan,
) -> tuple[tuple[RotationBlockRecord, ...], tuple[NonChannelPostCommitEffect, ...]]:
    """Reverts detached returning CONFIRMED tails for players displaced on either slot."""
    reverted_tails: list[RotationBlockRecord] = []
    effects: list[NonChannelPostCommitEffect] = []
    tail_targets = (
        (state.side_a.slot.id, displacement_plan.tail_user_id_a, state.side_b.end_utc),
        (state.side_b.slot.id, displacement_plan.tail_user_id_b, state.side_a.end_utc),
    )
    for slot_id, tail_uid, tail_start_utc in tail_targets:
        if tail_uid is None:
            continue
        reverted, tail_wakes = await revert_returning_tail_to_unconfirmed_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=state.rotation,
            slot_id=slot_id,
            user_id=tail_uid,
            tail_start_utc=tail_start_utc,
            now_utc=state.now_utc,
        )
        reverted_tails.extend(reverted)
        effects.extend(tail_wakes)
    return tuple(reverted_tails), tuple(effects)


def build_swap_boundary_and_sticky_effects(
    *,
    server_id: int,
    updated_rotation: RotationRecord,
    state: LoadedSwapState,
) -> tuple[NonChannelPostCommitEffect, ...]:
    """Emits destination stint-end playtime boundary wakes and a sticky board refresh effect."""
    effects: list[NonChannelPostCommitEffect] = []
    for dest_side, src_side in ((state.side_b, state.side_a), (state.side_a, state.side_b)):
        if src_side.holder_user_id is None:
            continue
        # Start scanning from the second block so CONFIRMED/NEEDS_COVER -> UNCONFIRMED
        # continuation transitions inside moved_blocks are not skipped.
        stint_end = find_earliest_stint_end(
            slot_map=dest_side.blocks_by_start,
            user_id=src_side.holder_user_id,
            stint_start_utc=state.current_block_utc,
            stint_end_utc=state.current_block_utc + BLOCK_STEP,
            horizon_end_utc=state.horizon_end_utc,
        )
        effects.append(
            SchedulerWakeEffect(
                wake_kind=RotationWakeKind.PLAYTIME_BOUNDARY,
                wake_at_utc=stint_end,
                rotation_id=updated_rotation.id,
            )
        )
    effects.append(
        StickyBoardEffect(
            server_id=server_id,
            channel_id=updated_rotation.channel_id,
            rotation_id=updated_rotation.id,
        )
    )
    return tuple(effects)
