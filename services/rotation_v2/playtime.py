"""Playtime session lifecycle and boundary reconciliation services for rotation v2."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from uuid import UUID

from data.common.validators import ensure_utc_datetime, validate_positive_snowflake
from data.rotation_v2.constants import (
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
from data.rotation_v2.protocols import RotationUnitOfWork, RotationUnitOfWorkFactory
from data.rotation_v2.types import (
    RotationBlockRecord,
    RotationCheckinRecord,
    RotationPlaytimeSessionRecord,
    RotationRecord,
)
from data.rotation_v2.validators import (
    ClosePlaytimeSessionInput,
    GetBlocksInput,
    ResolveCheckinInput,
    StartPlaytimeSessionInput,
    UpdateBlocksStateInput,
)
from services.rotation_v2.common import run_uow_with_post_commit_effects
from services.rotation_v2.effects import (
    EffectDispatchResult,
    NonChannelPostCommitEffect,
    RotationEffectDispatcher,
    SchedulerWakeEffect,
    StickyBoardEffect,
    merge_post_commit_effects,
)
from services.rotation_v2.grid import resolve_utc_now


@dataclass(frozen=True, slots=True)
class PlaytimeBoundaryResult:
    """Summary of promoting continuations and closing/starting sessions at a playtime boundary."""

    rotation: RotationRecord
    promoted_blocks: tuple[RotationBlockRecord, ...] = ()
    resolved_checkin_ids: tuple[UUID, ...] = ()
    resolved_checkin_message_ids: tuple[int, ...] = ()
    closed_sessions: tuple[RotationPlaytimeSessionRecord, ...] = ()
    started_sessions: tuple[RotationPlaytimeSessionRecord, ...] = ()
    deferred_user_conflict_slot_ids: tuple[UUID, ...] = ()
    effects: tuple[NonChannelPostCommitEffect, ...] = ()
    effect_result: EffectDispatchResult | None = None

    @property
    def has_changes(self) -> bool:
        """Returns True when any block promotion, check-in resolution, or session transition occurred."""
        return bool(self.promoted_blocks or self.resolved_checkin_ids or self.closed_sessions or self.started_sessions)


def _walk_contiguous_stint_end(
    *,
    blocks_by_key: Mapping[tuple[UUID, datetime], RotationBlockRecord],
    slot_id: UUID,
    user_id: int,
    start_block_utc: datetime,
    horizon_end_utc: datetime,
) -> datetime:
    """Walks forward through contiguous non-unconfirmed blocks for one stint and returns its end."""
    cursor = start_block_utc + BLOCK_STEP
    while cursor < horizon_end_utc:
        next_block = blocks_by_key.get((slot_id, cursor))
        if (
            next_block is None
            or next_block.user_id != user_id
            or next_block.state is RotationBlockState.UNCONFIRMED
            or next_block.starts_new_stint
        ):
            break
        cursor += BLOCK_STEP
    return cursor


def trace_session_continuity(
    *,
    blocks_by_key: Mapping[tuple[UUID, datetime], RotationBlockRecord],
    session: RotationPlaytimeSessionRecord,
    current_block: datetime,
    now_utc: datetime,
) -> tuple[datetime, bool]:
    """Walks forward from the session start and returns `(natural_end, reached_current_block)`."""
    if session.slot_id is None:
        return min(now_utc, current_block), False
    session_started_at = ensure_utc_datetime(session.started_at)
    session_floor = floor_30m(ts=session_started_at)
    cursor = session_floor
    # Walk forward from session start so a gap, handoff, or stint reset never over-credits
    # unheld outage time or leaves a stale pre-gap session open at `current_block`.
    while cursor < current_block:
        candidate = blocks_by_key.get((session.slot_id, cursor))
        if (
            candidate is None
            or candidate.user_id != session.user_id
            or candidate.state is RotationBlockState.UNCONFIRMED
            or (cursor > session_floor and candidate.starts_new_stint)
        ):
            return min(now_utc, max(session_started_at, cursor)), False
        cursor += BLOCK_STEP
    return min(now_utc, max(session_started_at, cursor)), True


async def start_playtime_session_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    rotation_id: UUID,
    slot_id: UUID,
    user_id: int,
    started_at: datetime,
    now_utc: datetime,
) -> RotationPlaytimeSessionRecord:
    """Opens a playtime session while enforcing `started_at <= now_utc` monotonicity."""
    normalized_start = ensure_utc_datetime(started_at)
    normalized_now = ensure_utc_datetime(now_utc)
    if normalized_start > normalized_now:
        raise ValueError("started_at cannot be in the future relative to now_utc")
    return await uow.playtime.start_session(
        StartPlaytimeSessionInput(
            rotation_id=rotation_id,
            server_id=server_id,
            slot_id=slot_id,
            user_id=user_id,
            started_at=normalized_start,
        )
    )


async def close_playtime_session_in_uow(
    *,
    uow: RotationUnitOfWork,
    session: RotationPlaytimeSessionRecord,
    ended_at: datetime,
    end_reason: RotationPlaytimeEndReason,
) -> RotationPlaytimeSessionRecord:
    """Closes an active playtime session, clamping `ended_at >= started_at` against clock skew."""
    effective_end = max(ensure_utc_datetime(ended_at), ensure_utc_datetime(session.started_at))
    return await uow.playtime.close_session(
        ClosePlaytimeSessionInput(
            session_id=session.id,
            ended_at=effective_end,
            end_reason=end_reason,
        )
    )


async def reconcile_playtime_boundaries_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    locked_rotation: RotationRecord,
    now_utc: datetime,
) -> PlaytimeBoundaryResult:
    """Promotes seamless continuations, closes ended sessions, and opens newly active sessions."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    now = ensure_utc_datetime(now_utc)
    if locked_rotation.server_id != server_id:
        raise ValueError(
            f"locked_rotation ({locked_rotation.server_id}, {locked_rotation.id}) does not match server ({server_id})"
        )
    if locked_rotation.status is not RotationStatus.RUNNING or locked_rotation.horizon_end_utc is None:
        return PlaytimeBoundaryResult(rotation=locked_rotation)

    current_block = floor_30m(ts=now)
    horizon_end = ensure_utc_datetime(locked_rotation.horizon_end_utc)

    active_sessions = await uow.playtime.list_active_for_rotation(rotation_id=locked_rotation.id)
    earliest_session_floor = min(
        (floor_30m(ts=ensure_utc_datetime(session.started_at)) for session in active_sessions),
        default=current_block - BLOCK_STEP,
    )
    # Read back to the earliest open session start so outages longer than 24h (before pruning runs)
    # still credit real held blocks instead of breaking on the first lookup.
    read_start = min(current_block - BLOCK_STEP, earliest_session_floor)
    read_end = max(horizon_end, current_block + BLOCK_STEP)
    blocks = await uow.schedule.get_blocks(
        GetBlocksInput(
            rotation_id=locked_rotation.id,
            server_id=server_id,
            start_utc=read_start,
            end_utc=read_end,
        )
    )
    blocks_by_key: dict[tuple[UUID, datetime], RotationBlockRecord] = {
        (block.slot_id, ensure_utc_datetime(block.block_start_utc)): block for block in blocks
    }
    # Precompute continuity once per active session so both continuation promotion (Phase 1)
    # and session retention (Phase 2) reject stale pre-gap or pre-reset sessions.
    continuity_by_session_id: dict[UUID, tuple[datetime, bool]] = {
        session.id: trace_session_continuity(
            blocks_by_key=blocks_by_key,
            session=session,
            current_block=current_block,
            now_utc=now,
        )
        for session in active_sessions
    }

    # Phase 1: Promote seamless CONFIRMED/NEEDS_COVER -> UNCONFIRMED continuations so active
    # players who already hold the preceding block never drop or get prompted at the boundary.
    promoted_blocks: list[RotationBlockRecord] = []
    resolved_checkin_ids: list[UUID] = []
    resolved_checkin_message_ids: list[int] = []
    promoted_slot_ids: set[UUID] = set()
    active_checkins: tuple[RotationCheckinRecord, ...] | None = None

    prev_block_start = current_block - BLOCK_STEP
    for session in active_sessions:
        if session.slot_id is None:
            continue
        _, reached_current_block = continuity_by_session_id[session.id]
        if not reached_current_block:
            continue
        prev_block = blocks_by_key.get((session.slot_id, prev_block_start))
        curr_block = blocks_by_key.get((session.slot_id, current_block))
        if (
            prev_block is None
            or prev_block.user_id != session.user_id
            or prev_block.state is RotationBlockState.UNCONFIRMED
        ):
            continue
        if (
            curr_block is None
            or curr_block.user_id != session.user_id
            or curr_block.state is not RotationBlockState.UNCONFIRMED
            or curr_block.starts_new_stint
        ):
            continue

        to_promote: list[datetime] = [current_block]
        cursor = current_block + BLOCK_STEP
        while cursor < read_end:
            next_block = blocks_by_key.get((session.slot_id, cursor))
            if (
                next_block is None
                or next_block.user_id != session.user_id
                or next_block.state is not RotationBlockState.UNCONFIRMED
                or next_block.starts_new_stint
            ):
                break
            to_promote.append(cursor)
            cursor += BLOCK_STEP

        updated_rows = await uow.schedule.update_blocks_state(
            UpdateBlocksStateInput(
                rotation_id=locked_rotation.id,
                server_id=server_id,
                slot_id=session.slot_id,
                block_starts_utc=tuple(to_promote),
                new_state=RotationBlockState.CONFIRMED,
                curr_time=now,
            )
        )
        promoted_blocks.extend(updated_rows)
        promoted_slot_ids.add(session.slot_id)
        for row in updated_rows:
            blocks_by_key[(row.slot_id, ensure_utc_datetime(row.block_start_utc))] = row

        # Lazy-load check-ins only if at least one continuation actually promoted.
        if active_checkins is None:
            active_checkins = await uow.checkins.list_active_for_rotation(rotation_id=locked_rotation.id)
        for checkin in active_checkins:
            if (
                checkin.status is RotationCheckinStatus.PINGED
                and checkin.slot_id == session.slot_id
                and checkin.user_id == session.user_id
                and ensure_utc_datetime(checkin.shift_start_utc) == current_block
            ):
                resolved = await uow.checkins.resolve(
                    ResolveCheckinInput(
                        checkin_id=checkin.id,
                        status=RotationCheckinStatus.CONFIRMED,
                        resolved_at=now,
                    )
                )
                resolved_checkin_ids.append(resolved.id)
                if checkin.message_id is not None:
                    resolved_checkin_message_ids.append(checkin.message_id)

    # Phase 2: Close ALL ended or stint-resetting sessions BEFORE opening any new sessions so
    # slot handoffs and cross-slot moves never collide on active uniqueness constraints.
    closed_sessions: list[RotationPlaytimeSessionRecord] = []
    remaining_active_slot_ids: set[UUID] = set()
    for session in active_sessions:
        if session.slot_id is None:
            continue
        curr_block = blocks_by_key.get((session.slot_id, current_block))
        natural_end, reached_current_block = continuity_by_session_id[session.id]
        is_stint_reset = (
            curr_block is not None
            and curr_block.starts_new_stint
            and ensure_utc_datetime(session.started_at) < current_block
        )
        stays_active = (
            reached_current_block
            and curr_block is not None
            and curr_block.user_id == session.user_id
            and curr_block.state is not RotationBlockState.UNCONFIRMED
            and not is_stint_reset
        )
        if stays_active:
            remaining_active_slot_ids.add(session.slot_id)
            continue

        closed = await close_playtime_session_in_uow(
            uow=uow,
            session=session,
            ended_at=natural_end,
            end_reason=RotationPlaytimeEndReason.SHIFT_ENDED,
        )
        closed_sessions.append(closed)

    # Phase 3: Open sessions for newly active confirmed/needs_cover blocks at `current_block`.
    default_start = current_block
    if locked_rotation.started_at is not None:
        default_start = max(current_block, min(now, ensure_utc_datetime(locked_rotation.started_at)))

    started_sessions: list[RotationPlaytimeSessionRecord] = []
    deferred_conflict_slot_ids: list[UUID] = []
    active_current_blocks = sorted(
        (
            block
            for (_, block_start), block in blocks_by_key.items()
            if block_start == current_block
            and block.state is not RotationBlockState.UNCONFIRMED
            and block.slot_id not in remaining_active_slot_ids
        ),
        key=lambda item: item.slot_id,
    )
    for block in active_current_blocks:
        try:
            started = await start_playtime_session_in_uow(
                uow=uow,
                server_id=server_id,
                rotation_id=locked_rotation.id,
                slot_id=block.slot_id,
                user_id=block.user_id,
                started_at=default_start,
                now_utc=now,
            )
        except RotationPlaytimeSessionConflictError as err:
            # Cross-rotation handoffs may race with the sibling rotation closing its ended session;
            # defer this slot and schedule an immediate retry wake instead of failing sibling slots.
            if err.conflict_kind is not RotationExclusivityConflictKind.SERVER_USER:
                raise
            deferred_conflict_slot_ids.append(block.slot_id)
            continue
        started_sessions.append(started)
        remaining_active_slot_ids.add(block.slot_id)

    # Phase 4: Emit the earliest next PLAYTIME_BOUNDARY wake for promoted or newly started stints,
    # and refresh the sticky board whenever a session closes or opens.
    effects: list[NonChannelPostCommitEffect] = []
    earliest_stint_end: datetime | None = None
    slots_to_track = promoted_slot_ids | {
        session.slot_id for session in started_sessions if session.slot_id is not None
    }
    for slot_id in slots_to_track:
        curr_block = blocks_by_key.get((slot_id, current_block))
        if curr_block is None or curr_block.state is RotationBlockState.UNCONFIRMED:
            continue
        stint_end = _walk_contiguous_stint_end(
            blocks_by_key=blocks_by_key,
            slot_id=slot_id,
            user_id=curr_block.user_id,
            start_block_utc=current_block,
            horizon_end_utc=read_end,
        )
        if earliest_stint_end is None or stint_end < earliest_stint_end:
            earliest_stint_end = stint_end
    if earliest_stint_end is not None:
        effects.append(
            SchedulerWakeEffect(
                wake_kind=RotationWakeKind.PLAYTIME_BOUNDARY,
                wake_at_utc=earliest_stint_end,
                rotation_id=locked_rotation.id,
            )
        )
    if deferred_conflict_slot_ids:
        effects.append(
            SchedulerWakeEffect(
                wake_kind=RotationWakeKind.PLAYTIME_BOUNDARY,
                wake_at_utc=now,
                rotation_id=locked_rotation.id,
            )
        )
    # Continuation-only promotions do not change OPEN/Needs Cover gaps; only session edges do.
    if closed_sessions or started_sessions:
        effects.append(
            StickyBoardEffect(
                server_id=server_id,
                channel_id=locked_rotation.channel_id,
                rotation_id=locked_rotation.id,
            )
        )

    return PlaytimeBoundaryResult(
        rotation=locked_rotation,
        promoted_blocks=tuple(promoted_blocks),
        resolved_checkin_ids=tuple(resolved_checkin_ids),
        resolved_checkin_message_ids=tuple(dict.fromkeys(resolved_checkin_message_ids)),
        closed_sessions=tuple(closed_sessions),
        started_sessions=tuple(started_sessions),
        deferred_user_conflict_slot_ids=tuple(deferred_conflict_slot_ids),
        effects=merge_post_commit_effects(effects),
    )


async def reconcile_playtime_boundaries(
    *,
    server_id: int,
    rotation_id: UUID,
    now_utc: datetime | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> PlaytimeBoundaryResult | None:
    """Locks a running rotation, reconciles playtime boundaries, commits changes, and dispatches wakes."""
    validate_positive_snowflake(value=server_id, field_name="server_id")

    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[PlaytimeBoundaryResult | None, tuple[NonChannelPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        locked = await uow.rotations.lock_for_update(server_id=server_id, rotation_id=rotation_id)
        if locked is None or locked.status is not RotationStatus.RUNNING:
            return None, ()
        result = await reconcile_playtime_boundaries_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=locked,
            now_utc=now,
        )
        if result.has_changes:
            await uow.commit()
            return result, result.effects
        return result, ()

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name="rotation_v2.reconcile_playtime_boundaries",
    )
    if result is None:
        return None
    # When every starting slot hit a cross-rotation user conflict, nothing committed inside the UoW,
    # so dispatch the retry wake directly outside the uncommitted-effects guard.
    if not result.has_changes and result.deferred_user_conflict_slot_ids and result.effects and dispatcher is not None:
        effect_result = await dispatcher.dispatch(result.effects, include_channel_effects=False)
    return replace(result, effect_result=effect_result)
