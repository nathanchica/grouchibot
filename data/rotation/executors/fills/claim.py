from collections.abc import Sequence
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.errors import (
    RotationClaimGapUnavailableError,
    RotationClaimSelfShiftError,
    RotationShiftOverlapError,
)
from data.common.validators import ensure_utc_datetime
from data.rotation.constants import (
    RotationCheckinStatus,
    RotationFillStatus,
    RotationOptOutReason,
    RotationShiftSource,
)
from data.rotation.executors.fills._helpers import (
    extract_prompt_message_id,
    load_shift_optional,
)
from data.rotation.executors.overrides._helpers import (
    CHECKIN_LEAD,
    MAX_SHIFT_DURATION,
    delete_shifts_by_ids,
    reconcile_contiguous_following_checkin,
    shift_to_effective_span,
    walk_prior_chain_start,
)
from data.rotation.executors.overrides.common import (
    insert_rotation_opt_out,
    select_user_shift_overlap_conflict,
)
from data.rotation.grid import ceil_30m, floor_30m, round_nearest_30m
from data.rotation.models import Rotation, RotationFillRequest, RotationShift
from data.rotation.types import ClaimedRotationGapData


def _resolve_open_or_seeking_gap_from_shifts(
    *,
    shifts: Sequence[RotationShift],
    target_gap_start_utc: datetime,
    curr_time: datetime,
    horizon_end_utc: datetime,
    slot_id: UUID,
) -> tuple[datetime, datetime, RotationShift | None]:
    """Resolves `[live_gap_start_utc, live_gap_end_utc)` and optional `seeking_fill` shift."""
    # Probe at max(target_gap_start_utc, curr_time) so slightly stale sticky clicks still match
    # an active seeking_fill shift or detect a newly assigned covering shift.
    probe_utc = max(target_gap_start_utc, curr_time)
    for row in shifts:
        row_start = ensure_utc_datetime(row.start_utc)
        row_end = ensure_utc_datetime(row.end_utc)
        if row_start <= probe_utc < row_end:
            if row.checkin_status is RotationCheckinStatus.SEEKING_FILL:
                return row_start, row_end, row
            raise RotationClaimGapUnavailableError(
                slot_id=slot_id,
                reason="target window is already covered by a scheduled shift",
            )

    # Otherwise probe_utc falls in an open gap; find the bounding shifts.
    prev_end = curr_time
    next_start = horizon_end_utc
    for row in shifts:
        row_start = ensure_utc_datetime(row.start_utc)
        row_end = ensure_utc_datetime(row.end_utc)
        if row_end <= probe_utc:
            prev_end = max(prev_end, row_end)
        elif row_start > probe_utc:
            next_start = min(next_start, row_start)
            break

    live_start = max(prev_end, probe_utc)
    if next_start <= live_start:
        raise RotationClaimGapUnavailableError(slot_id=slot_id, reason="no open gap remains at target time")
    return live_start, next_start, None


async def _resolve_claim_target(
    *,
    session: AsyncSession,
    rotation: Rotation,
    slot_id: UUID,
    fill_request_id: UUID | None,
    target_gap_start_utc: datetime | None,
    curr_time: datetime,
    horizon_end_utc: datetime,
) -> tuple[datetime, datetime, RotationFillRequest | None, RotationShift | None]:
    """Resolves the live gap bounds, optional active fill request, and optional `seeking_fill` shift."""
    if fill_request_id is not None:
        stmt = (
            select(RotationFillRequest)
            .where(
                RotationFillRequest.rotation_id == rotation.id,
                RotationFillRequest.id == fill_request_id,
            )
            .execution_options(populate_existing=True)
        )
        fill_request = (await session.execute(stmt)).scalar_one_or_none()
        if (
            fill_request is None
            or fill_request.slot_id != slot_id
            or fill_request.status is not RotationFillStatus.ACTIVE
        ):
            raise RotationClaimGapUnavailableError(slot_id=slot_id, reason="fill request is no longer active")

        live_start = ensure_utc_datetime(fill_request.gap_start_utc)
        live_end = ensure_utc_datetime(fill_request.gap_end_utc)

        if fill_request.shift_id is not None:
            seeking_shift = await load_shift_optional(
                session=session,
                rotation_id=rotation.id,
                shift_id=fill_request.shift_id,
            )
            if seeking_shift is None or seeking_shift.checkin_status is not RotationCheckinStatus.SEEKING_FILL:
                raise RotationClaimGapUnavailableError(
                    slot_id=slot_id,
                    reason="linked shift is no longer seeking fill",
                )
            return live_start, live_end, fill_request, seeking_shift

        # For open-slot fill requests, verify no recomputed shift now covers or bounds the tail.
        probe_start = max(curr_time, live_start)
        overlap_stmt = (
            select(RotationShift)
            .where(
                RotationShift.rotation_id == rotation.id,
                RotationShift.slot_id == slot_id,
                RotationShift.end_utc > probe_start,
                RotationShift.start_utc < live_end,
            )
            .order_by(RotationShift.start_utc.asc(), RotationShift.id.asc())
            .execution_options(populate_existing=True)
        )
        covering_shifts = (await session.execute(overlap_stmt)).scalars().all()
        for row in covering_shifts:
            row_start = ensure_utc_datetime(row.start_utc)
            row_end = ensure_utc_datetime(row.end_utc)
            if row_start <= probe_start < row_end:
                raise RotationClaimGapUnavailableError(
                    slot_id=slot_id,
                    reason="target window is already covered by a scheduled shift",
                )
            if row_start > probe_start:
                live_end = min(live_end, row_start)
                break
        if live_end <= probe_start:
            raise RotationClaimGapUnavailableError(slot_id=slot_id, reason="no open gap remains for fill request")
        return live_start, live_end, fill_request, None

    if target_gap_start_utc is None:
        raise RotationClaimGapUnavailableError(slot_id=slot_id, reason="target gap start time is required")
    norm_target = ensure_utc_datetime(target_gap_start_utc)
    slot_shifts_stmt = (
        select(RotationShift)
        .where(
            RotationShift.rotation_id == rotation.id,
            RotationShift.slot_id == slot_id,
            RotationShift.end_utc > curr_time,
            RotationShift.start_utc < horizon_end_utc,
        )
        .order_by(RotationShift.start_utc.asc(), RotationShift.id.asc())
        .execution_options(populate_existing=True)
    )
    slot_shifts = (await session.execute(slot_shifts_stmt)).scalars().all()
    live_start, live_end, seeking_shift = _resolve_open_or_seeking_gap_from_shifts(
        shifts=slot_shifts,
        target_gap_start_utc=norm_target,
        curr_time=curr_time,
        horizon_end_utc=horizon_end_utc,
        slot_id=slot_id,
    )
    if seeking_shift is not None:
        fill_stmt = (
            select(RotationFillRequest)
            .where(
                RotationFillRequest.rotation_id == rotation.id,
                RotationFillRequest.shift_id == seeking_shift.id,
                RotationFillRequest.status == RotationFillStatus.ACTIVE,
            )
            .execution_options(populate_existing=True)
        )
        fill_request = (await session.execute(fill_stmt)).scalar_one_or_none()
    else:
        open_fill_stmt = (
            select(RotationFillRequest)
            .where(
                RotationFillRequest.rotation_id == rotation.id,
                RotationFillRequest.slot_id == slot_id,
                RotationFillRequest.status == RotationFillStatus.ACTIVE,
                RotationFillRequest.shift_id.is_(None),
                RotationFillRequest.gap_end_utc > live_start,
                RotationFillRequest.gap_start_utc < live_end,
            )
            .order_by(RotationFillRequest.gap_start_utc.asc(), RotationFillRequest.id.asc())
            .limit(1)
            .execution_options(populate_existing=True)
        )
        fill_request = (await session.execute(open_fill_stmt)).scalar_one_or_none()
    return live_start, live_end, fill_request, seeking_shift


def _compute_claim_window(
    *,
    slot_id: UUID,
    user_id: int,
    live_gap_start_utc: datetime,
    live_gap_end_utc: datetime,
    seeking_shift: RotationShift | None,
    requested_duration_seconds: int | None,
    is_full: bool,
    curr_time: datetime,
) -> tuple[datetime, datetime]:
    """Validates lead window and self-claim guards, returning clamped `(claim_start_utc, claim_end_utc)`."""
    if live_gap_start_utc > curr_time + CHECKIN_LEAD or curr_time >= live_gap_end_utc:
        raise RotationClaimGapUnavailableError(
            slot_id=slot_id,
            reason="gap has already ended or is not yet within the 15-minute claim window",
        )
    if seeking_shift is not None and int(seeking_shift.user_id) == user_id:
        raise RotationClaimSelfShiftError(shift_id=seeking_shift.id, user_id=user_id)

    claim_start_utc = max(curr_time, live_gap_start_utc)
    if claim_start_utc >= live_gap_end_utc:
        raise RotationClaimGapUnavailableError(slot_id=slot_id, reason="no remaining time in gap")

    max_18h_cap = claim_start_utc + MAX_SHIFT_DURATION
    if is_full:
        claim_end_utc = min(live_gap_end_utc, max_18h_cap)
    else:
        if requested_duration_seconds is None or requested_duration_seconds <= 0:
            raise ValueError("requested_duration_seconds must be a positive integer when is_full is False")
        raw_end = claim_start_utc + timedelta(seconds=requested_duration_seconds)
        snapped_end = round_nearest_30m(ts=raw_end)
        aligned_18h_cap = floor_30m(ts=max_18h_cap)
        claim_end_utc = min(live_gap_end_utc, aligned_18h_cap, snapped_end)
        if claim_end_utc <= claim_start_utc:
            claim_end_utc = min(live_gap_end_utc, max_18h_cap, ceil_30m(ts=claim_start_utc))

    if claim_end_utc <= claim_start_utc:
        raise RotationClaimGapUnavailableError(slot_id=slot_id, reason="computed claim end is not after start")
    return claim_start_utc, claim_end_utc


async def _relieve_seeking_fill_shift(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    seeking_shift: RotationShift,
    fill_request: RotationFillRequest | None,
    claim_start_utc: datetime,
    live_gap_end_utc: datetime,
    curr_time: datetime,
) -> int:
    """Records `shift_dropped` for the relieved holder and trims/deletes the `seeking_fill` shift."""
    relieved_user_id = int(seeking_shift.user_id)
    opt_out_end = max(live_gap_end_utc, ensure_utc_datetime(seeking_shift.end_utc))
    await insert_rotation_opt_out(
        session=session,
        rotation_id=rotation_id,
        user_id=relieved_user_id,
        start_utc=claim_start_utc,
        end_utc=opt_out_end,
        reason=RotationOptOutReason.SHIFT_DROPPED,
        curr_time=curr_time,
    )
    if fill_request is not None:
        fill_request.shift_id = None
        await session.flush()

    seeking_start = ensure_utc_datetime(seeking_shift.start_utc)
    if seeking_start < claim_start_utc:
        # Reset check-in fields on trimmed historical prefix so it never remains in seeking_fill.
        seeking_shift.end_utc = claim_start_utc
        seeking_shift.checkin_status = RotationCheckinStatus.NOT_REQUIRED
        seeking_shift.checkin_pinged_at = None
        seeking_shift.checkin_message_id = None
        seeking_shift.updated_at = curr_time
    else:
        await delete_shifts_by_ids(session=session, rotation_id=rotation_id, shift_ids=(seeking_shift.id,))
    await session.flush()
    return relieved_user_id


async def _finalize_claimed_fill_request(
    *,
    session: AsyncSession,
    fill_request: RotationFillRequest | None,
    claim_end_utc: datetime,
    live_gap_end_utc: datetime,
    curr_time: datetime,
) -> bool:
    """Closes the fill request when immediate/full coverage is satisfied, or trims `gap_start_utc`."""
    if fill_request is None:
        return False

    immediate_close_boundary = ceil_30m(ts=curr_time + CHECKIN_LEAD)
    request_gap_end = ensure_utc_datetime(fill_request.gap_end_utc)
    if (
        claim_end_utc >= immediate_close_boundary
        or claim_end_utc >= live_gap_end_utc
        or claim_end_utc >= request_gap_end
    ):
        fill_request.status = RotationFillStatus.FILLED
        fill_request.shift_id = None
        fill_request.next_escalation_at = None
        fill_request_closed = True
    else:
        fill_request.shift_id = None
        fill_request.gap_start_utc = claim_end_utc
        fill_request_closed = False
    fill_request.updated_at = curr_time
    await session.flush()
    return fill_request_closed


async def claim_rotation_gap(
    *,
    session: AsyncSession,
    rotation: Rotation,
    user_id: int,
    slot_id: UUID,
    fill_request_id: UUID | None,
    target_gap_start_utc: datetime | None,
    requested_duration_seconds: int | None,
    is_full: bool,
    curr_time: datetime,
) -> ClaimedRotationGapData:
    """Atomically claims an open or `seeking_fill` rotation gap with GiST-safe ordering.

    Args:
        session: Active SQLAlchemy async session.
        rotation: Locked running `Rotation` row.
        user_id: Claimer Discord snowflake ID.
        slot_id: Target slot UUID.
        fill_request_id: Optional active fill request UUID when claiming from a fill card.
        target_gap_start_utc: Optional target gap start UTC when claiming from the sticky board.
        requested_duration_seconds: Requested duration in seconds when `is_full` is `False`.
        is_full: Whether to claim the entire live gap (clamped to 18 hours).
        curr_time: Current UTC timestamp.

    Returns:
        A `ClaimedRotationGapData` summarizing the created shift, relieved holder, and fill state.
    """
    norm_now = ensure_utc_datetime(curr_time)
    if rotation.horizon_end_utc is None:
        raise RotationClaimGapUnavailableError(slot_id=slot_id, reason="rotation has no active schedule horizon")
    horizon_end_utc = ensure_utc_datetime(rotation.horizon_end_utc)

    # Phase 1: Resolve the live gap window and validate claimability/duration bounds.
    live_gap_start_utc, live_gap_end_utc, fill_request, seeking_shift = await _resolve_claim_target(
        session=session,
        rotation=rotation,
        slot_id=slot_id,
        fill_request_id=fill_request_id,
        target_gap_start_utc=target_gap_start_utc,
        curr_time=norm_now,
        horizon_end_utc=horizon_end_utc,
    )
    claim_start_utc, claim_end_utc = _compute_claim_window(
        slot_id=slot_id,
        user_id=user_id,
        live_gap_start_utc=live_gap_start_utc,
        live_gap_end_utc=live_gap_end_utc,
        seeking_shift=seeking_shift,
        requested_duration_seconds=requested_duration_seconds,
        is_full=is_full,
        curr_time=norm_now,
    )

    # Phase 2: Check server-wide overlap conflict for the claimer before mutating shifts.
    conflict = await select_user_shift_overlap_conflict(
        session=session,
        server_id=rotation.server_id,
        user_id=user_id,
        start_utc=claim_start_utc,
        end_utc=claim_end_utc,
    )
    if conflict is not None:
        raise RotationShiftOverlapError(
            user_id=user_id,
            conflict_rotation_id=conflict.rotation_id,
            conflict_alias=conflict.alias,
            conflict_team_name=conflict.team_name,
            conflict_slot_name=conflict.slot_name,
            conflict_start_utc=conflict.start_utc,
            conflict_end_utc=conflict.end_utc,
            is_same_rotation=conflict.rotation_id == rotation.id,
        )

    # Phase 3: Relieve any seeking_fill shift and flush before inserting the fill shift for GiST safety.
    prompt_message_id = extract_prompt_message_id(fill_request=fill_request)
    relieved_user_id: int | None = None
    if seeking_shift is not None:
        relieved_user_id = await _relieve_seeking_fill_shift(
            session=session,
            rotation_id=rotation.id,
            seeking_shift=seeking_shift,
            fill_request=fill_request,
            claim_start_utc=claim_start_utc,
            live_gap_end_utc=live_gap_end_utc,
            curr_time=norm_now,
        )

    created_shift = RotationShift(
        id=uuid4(),
        rotation_id=rotation.id,
        server_id=rotation.server_id,
        slot_id=slot_id,
        user_id=user_id,
        start_utc=claim_start_utc,
        end_utc=claim_end_utc,
        source=RotationShiftSource.FILL,
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
        checkin_message_id=None,
        checkin_pinged_at=None,
        created_at=norm_now,
        updated_at=norm_now,
    )
    session.add(created_shift)
    await session.flush()

    # Phase 4: Reconcile any contiguous following check-in using the claimer's prior 18h chain origin.
    following_stmt = (
        select(RotationShift)
        .where(
            RotationShift.rotation_id == rotation.id,
            RotationShift.slot_id == slot_id,
            RotationShift.start_utc == claim_end_utc,
        )
        .execution_options(populate_existing=True)
    )
    following_rows = (await session.execute(following_stmt)).scalars().all()
    superseded_checkin_ids: list[int] = []
    if following_rows:
        prior_stmt = (
            select(RotationShift)
            .where(
                RotationShift.rotation_id == rotation.id,
                RotationShift.slot_id == slot_id,
                RotationShift.end_utc >= claim_start_utc - MAX_SHIFT_DURATION,
                RotationShift.end_utc <= claim_start_utc,
            )
            .order_by(RotationShift.end_utc.asc(), RotationShift.id.asc())
            .execution_options(populate_existing=True)
        )
        prior_rows = (await session.execute(prior_stmt)).scalars().all()
        prior_chain_start = walk_prior_chain_start(
            prior_rows=[shift_to_effective_span(shift=row) for row in prior_rows],
            user_id=user_id,
            target_start_utc=claim_start_utc,
        )
        chain_origin_utc = (
            prior_chain_start
            if prior_chain_start is not None and (claim_end_utc - prior_chain_start) <= MAX_SHIFT_DURATION
            else claim_start_utc
        )
        await reconcile_contiguous_following_checkin(
            session=session,
            rotation_id=rotation.id,
            following_candidates=[shift_to_effective_span(shift=row) for row in following_rows],
            user_id=user_id,
            new_end_utc=claim_end_utc,
            chain_origin_utc=chain_origin_utc,
            curr_time=norm_now,
            superseded_message_ids=superseded_checkin_ids,
        )

    fill_request_closed = await _finalize_claimed_fill_request(
        session=session,
        fill_request=fill_request,
        claim_end_utc=claim_end_utc,
        live_gap_end_utc=live_gap_end_utc,
        curr_time=norm_now,
    )
    return ClaimedRotationGapData(
        shift=created_shift,
        relieved_user_id=relieved_user_id,
        claim_start_utc=claim_start_utc,
        claim_end_utc=claim_end_utc,
        fill_request=fill_request,
        fill_request_closed=fill_request_closed,
        prompt_message_id=prompt_message_id,
        superseded_checkin_message_ids=tuple(dict.fromkeys(superseded_checkin_ids)),
    )
