from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.errors import RotationClaimGapUnavailableError
from data.common.validators import ensure_utc_datetime
from data.rotation.constants import (
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationOptOutReason,
    RotationShiftSource,
)
from data.rotation.executors.fills._helpers import trim_and_delete_user_slot_shifts
from data.rotation.executors.overrides._helpers import MAX_SHIFT_DURATION
from data.rotation.executors.overrides.common import (
    cancel_or_trim_overlapped_fill_requests,
    insert_rotation_opt_out,
)
from data.rotation.grid import floor_30m
from data.rotation.models import (
    RotationFillRequest,
    RotationShift,
    RotationSlot,
    RotationTeam,
)
from data.rotation.types import PreparedSeekingFillTailData, UserCoverTargetChain


def _build_cover_target_chain(
    *,
    rotation_id: UUID,
    user_id: int,
    group: Sequence[Any],
    curr_time: datetime,
) -> UserCoverTargetChain:
    """Builds a `UserCoverTargetChain` DTO from a non-empty contiguous group of shift rows."""
    first = group[0]
    last = group[-1]
    chain_start_utc = ensure_utc_datetime(first.start_utc)
    chain_end_utc = ensure_utc_datetime(last.end_utc)
    return UserCoverTargetChain(
        rotation_id=rotation_id,
        team_id=first.team_id,
        team_name=first.team_name,
        slot_id=first.slot_id,
        slot_name=first.slot_name,
        user_id=user_id,
        chain_start_utc=chain_start_utc,
        chain_end_utc=chain_end_utc,
        is_active=chain_start_utc <= curr_time < chain_end_utc,
        shift_ids=tuple(item.id for item in group),
    )


async def select_user_cover_target_chain(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    user_id: int,
    curr_time: datetime,
    horizon_end_utc: datetime,
) -> UserCoverTargetChain | None:
    """Selects a player's active contiguous shift chain, or else earliest upcoming chain.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Target rotation UUID.
        user_id: Player Discord snowflake ID.
        curr_time: Current UTC timestamp.
        horizon_end_utc: Exclusive schedule horizon upper bound in UTC.

    Returns:
        The matching `UserCoverTargetChain`, or `None` if the player has no active or upcoming shifts.
    """
    norm_now = ensure_utc_datetime(curr_time)
    norm_horizon = ensure_utc_datetime(horizon_end_utc)

    stmt = (
        select(
            RotationShift.id,
            RotationShift.slot_id,
            RotationShift.start_utc,
            RotationShift.end_utc,
            RotationSlot.name.label("slot_name"),
            RotationSlot.team_id,
            RotationTeam.name.label("team_name"),
        )
        .join(RotationSlot, RotationSlot.id == RotationShift.slot_id)
        .join(RotationTeam, RotationTeam.id == RotationSlot.team_id)
        .where(
            RotationShift.rotation_id == rotation_id,
            RotationShift.user_id == user_id,
            RotationShift.end_utc > norm_now,
            RotationShift.start_utc < norm_horizon,
        )
        .order_by(RotationShift.start_utc.asc(), RotationShift.id.asc())
    )
    rows = (await session.execute(stmt)).all()
    if not rows:
        return None

    # Group contiguous shifts on the same slot into chains.
    chains: list[UserCoverTargetChain] = []
    current_group: list[Any] = [rows[0]]
    for row in rows[1:]:
        prev = current_group[-1]
        if row.slot_id == prev.slot_id and ensure_utc_datetime(row.start_utc) == ensure_utc_datetime(prev.end_utc):
            current_group.append(row)
        else:
            chains.append(
                _build_cover_target_chain(
                    rotation_id=rotation_id,
                    user_id=user_id,
                    group=current_group,
                    curr_time=norm_now,
                )
            )
            current_group = [row]

    chains.append(
        _build_cover_target_chain(
            rotation_id=rotation_id,
            user_id=user_id,
            group=current_group,
            curr_time=norm_now,
        )
    )

    for chain in chains:
        if chain.is_active:
            return chain
    return chains[0]


async def release_shift_chain_for_cover(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    slot_id: UUID,
    user_id: int,
    effective_cutoff_utc: datetime,
    chain_start_utc: datetime,
    chain_end_utc: datetime,
    curr_time: datetime,
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Releases a future shift chain (`>= ceil_30m(now + 15m)`) and records a `cover_requested` opt-out.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Target rotation UUID.
        slot_id: Target slot UUID.
        user_id: Shift holder Discord snowflake ID.
        effective_cutoff_utc: Inclusive UTC cutoff from which the chain is released.
        chain_start_utc: Inclusive start of the full contiguous chain.
        chain_end_utc: Exclusive end of the full contiguous chain.
        curr_time: Current UTC timestamp.

    Returns:
        A tuple of `(superseded_checkin_message_ids, cancelled_fill_prompt_message_ids)`.
    """
    norm_cutoff = ensure_utc_datetime(effective_cutoff_utc)
    norm_start = ensure_utc_datetime(chain_start_utc)
    norm_end = ensure_utc_datetime(chain_end_utc)
    norm_now = ensure_utc_datetime(curr_time)
    if norm_end <= norm_start:
        raise ValueError("chain_end_utc must be after chain_start_utc")
    if norm_cutoff < norm_start or norm_cutoff >= norm_end:
        raise ValueError("effective_cutoff_utc must fall within [chain_start_utc, chain_end_utc)")

    trimmed = await trim_and_delete_user_slot_shifts(
        session=session,
        rotation_id=rotation_id,
        slot_id=slot_id,
        user_id=user_id,
        cutoff_utc=norm_cutoff,
        window_end_utc=norm_end,
        curr_time=norm_now,
        cancel_fills_for_trimmed=True,
    )
    await insert_rotation_opt_out(
        session=session,
        rotation_id=rotation_id,
        user_id=user_id,
        start_utc=norm_cutoff,
        end_utc=norm_end,
        reason=RotationOptOutReason.COVER_REQUESTED,
        curr_time=norm_now,
    )
    await session.flush()
    return trimmed.superseded_checkin_message_ids, trimmed.cancelled_fill_prompt_message_ids


async def prepare_seeking_fill_tail_and_opt_out(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    slot_id: UUID,
    user_id: int,
    opt_out_start_utc: datetime,
    chain_end_utc: datetime,
    tail_cutoff_utc: datetime,
    reason: RotationOptOutReason,
    curr_time: datetime,
) -> PreparedSeekingFillTailData:
    """Records an opt-out and clears the unlocked tail before `recompute_running_rotation_locked`.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Target rotation UUID.
        slot_id: Target slot UUID.
        user_id: Shift holder Discord snowflake ID.
        opt_out_start_utc: Inclusive start of the `RotationOptOut` window.
        chain_end_utc: Exclusive end of the `RotationOptOut` and shift chain window.
        tail_cutoff_utc: Unlocked tail cutoff (`ceil_30m(now + 15m)`) cleared prior to recompute.
        reason: Opt-out reason (`cover_requested` or `checkin_unconfirmed`).
        curr_time: Current UTC timestamp.

    Returns:
        A `PreparedSeekingFillTailData` summarizing deleted/trimmed tail shifts and superseded cards.
    """
    norm_opt_start = ensure_utc_datetime(opt_out_start_utc)
    norm_end = ensure_utc_datetime(chain_end_utc)
    norm_tail = ensure_utc_datetime(tail_cutoff_utc)
    norm_now = ensure_utc_datetime(curr_time)
    if norm_end <= norm_opt_start:
        raise ValueError("chain_end_utc must be after opt_out_start_utc")

    await insert_rotation_opt_out(
        session=session,
        rotation_id=rotation_id,
        user_id=user_id,
        start_utc=norm_opt_start,
        end_utc=norm_end,
        reason=reason,
        curr_time=norm_now,
    )
    trimmed = await trim_and_delete_user_slot_shifts(
        session=session,
        rotation_id=rotation_id,
        slot_id=slot_id,
        user_id=user_id,
        cutoff_utc=norm_tail,
        window_end_utc=norm_end,
        curr_time=norm_now,
        cancel_fills_for_trimmed=True,
    )
    await session.flush()
    return PreparedSeekingFillTailData(
        deleted_shift_ids=trimmed.deleted_shift_ids,
        trimmed_shift_id=trimmed.trimmed_shift_id,
        superseded_checkin_message_ids=trimmed.superseded_checkin_message_ids,
        cancelled_fill_prompt_message_ids=trimmed.cancelled_fill_prompt_message_ids,
    )


async def finalize_seeking_fill_shift_and_request(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    server_id: int,
    slot_id: UUID,
    user_id: int,
    seeking_start_utc: datetime,
    max_end_utc: datetime,
    requested_by_user_id: int | None,
    reason: RotationFillReason,
    curr_time: datetime,
) -> tuple[RotationShift, RotationFillRequest, tuple[int, ...], tuple[int, ...]]:
    """Coalesces a `seeking_fill` shift and creates its 1:1 active `RotationFillRequest`.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Target rotation UUID.
        server_id: Server Discord snowflake ID.
        slot_id: Target slot UUID.
        user_id: Holder Discord snowflake ID.
        seeking_start_utc: Inclusive start of the `seeking_fill` window.
        max_end_utc: Exclusive upper bound (typically original `chain_end_utc`).
        requested_by_user_id: User ID that triggered the fill request, or `None`.
        reason: Fill request reason (`cover_requested` or `checkin_unconfirmed`).
        curr_time: Current UTC timestamp.

    Returns:
        A tuple of `(created_shift, created_fill_request, superseded_checkin_message_ids, cancelled_fill_prompt_ids)`.
    """
    norm_start = ensure_utc_datetime(seeking_start_utc)
    norm_max_end = ensure_utc_datetime(max_end_utc)
    norm_now = ensure_utc_datetime(curr_time)
    if norm_max_end <= norm_start:
        raise ValueError("max_end_utc must be after seeking_start_utc")

    # Phase 1: Find the earliest shift held by another user overlapping or following seeking_start_utc
    # so the coalesced seeking_fill row never overlaps a recomputed teammate shift.
    other_stmt = (
        select(RotationShift.start_utc)
        .where(
            RotationShift.rotation_id == rotation_id,
            RotationShift.slot_id == slot_id,
            RotationShift.user_id != user_id,
            RotationShift.end_utc > norm_start,
        )
        .order_by(RotationShift.start_utc.asc())
        .limit(1)
    )
    other_start_raw = (await session.execute(other_stmt)).scalar_one_or_none()
    next_other_start = ensure_utc_datetime(other_start_raw) if other_start_raw is not None else norm_max_end

    # Clamp to 18h via floor_30m(seeking_start_utc + 18h) to satisfy ck_rotation_shifts_max_duration.
    max_18h_end = floor_30m(ts=norm_start + MAX_SHIFT_DURATION)
    coalesced_end_utc = min(norm_max_end, next_other_start, max_18h_end)
    if coalesced_end_utc <= norm_start:
        raise RotationClaimGapUnavailableError(
            slot_id=slot_id,
            reason="no uncovered seeking_fill window remains after recompute",
        )

    # Phase 2: Clear the holder's overlapping shifts and cancel any overlapping active fill requests
    # (including open-slot requests) so no duplicate active fill request coexists on the same gap.
    trimmed = await trim_and_delete_user_slot_shifts(
        session=session,
        rotation_id=rotation_id,
        slot_id=slot_id,
        user_id=user_id,
        cutoff_utc=norm_start,
        window_end_utc=coalesced_end_utc,
        curr_time=norm_now,
        cancel_fills_for_trimmed=True,
    )
    _, overlapped_prompt_ids = await cancel_or_trim_overlapped_fill_requests(
        session=session,
        rotation_id=rotation_id,
        slot_id=slot_id,
        start_utc=norm_start,
        end_utc=coalesced_end_utc,
        overlapped_shift_ids=(),
        curr_time=norm_now,
        cancel_all_overlapped=True,
    )
    cancelled_prompt_ids = tuple(dict.fromkeys((*trimmed.cancelled_fill_prompt_message_ids, *overlapped_prompt_ids)))

    # Flush deletions/trims before inserting the coalesced seeking_fill row to satisfy GiST exclusion.
    await session.flush()

    # Phase 3: Insert the coalesced seeking_fill shift and its 1:1 active RotationFillRequest.
    seeking_shift = RotationShift(
        id=uuid4(),
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        user_id=user_id,
        start_utc=norm_start,
        end_utc=coalesced_end_utc,
        source=trimmed.original_source or RotationShiftSource.AUTO,
        checkin_status=RotationCheckinStatus.SEEKING_FILL,
        checkin_message_id=None,
        checkin_pinged_at=None,
        created_at=norm_now,
        updated_at=norm_now,
    )
    session.add(seeking_shift)
    await session.flush()

    fill_request = RotationFillRequest(
        id=uuid4(),
        rotation_id=rotation_id,
        slot_id=slot_id,
        shift_id=seeking_shift.id,
        requested_by_user_id=requested_by_user_id,
        reason=reason,
        gap_start_utc=norm_start,
        gap_end_utc=coalesced_end_utc,
        status=RotationFillStatus.ACTIVE,
        pinged_user_ids=[],
        next_escalation_at=None,
        prompt_message_id=None,
        created_at=norm_now,
        updated_at=norm_now,
    )
    session.add(fill_request)
    await session.flush()
    return seeking_shift, fill_request, trimmed.superseded_checkin_message_ids, cancelled_prompt_ids
