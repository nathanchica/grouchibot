"""Unit tests for `services.rotation_v2.grid`."""

from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

import pytest

from data.rotation_v2.constants import (
    RotationBlockSource,
    RotationBlockState,
    RotationFillReason,
    RotationFillStatus,
    RotationOptOutReason,
)
from data.rotation_v2.types import (
    RotationBlockRecord,
    RotationFillRequestRecord,
    RotationOptOutRecord,
    RotationSlotRecord,
    RotationTeamRecord,
)
from services.availability.types import UtcAvailabilityInterval
from services.rotation_v2.grid import (
    BlockGapSpan,
    build_claimable_gaps,
    compute_auto_schedule_start_utc,
    compute_lookback_start_utc,
    compute_open_block_gaps,
    compute_target_horizon_end_utc,
    count_following_stint_blocks,
    count_preceding_stint_blocks,
    derive_shift_runs,
    index_opt_out_blocks_by_user,
    is_block_auto_schedulable,
    is_block_imminent_or_active,
    is_horizon_replenish_due,
    iter_30m_blocks,
    project_full_30m_blocks,
    resolve_fill_ping_target_block,
    resolve_utc_now,
)

BASE_DAY = datetime(2026, 12, 22, 0, 0, 0, tzinfo=UTC)


def _utc(hour: int, minute: int = 0, second: int = 0, microsecond: int = 0) -> datetime:
    return BASE_DAY + timedelta(hours=hour, minutes=minute, seconds=second, microseconds=microsecond)


def _block(
    *,
    rotation_id: UUID,
    slot_id: UUID,
    start_utc: datetime,
    user_id: int = 10,
    source: RotationBlockSource = RotationBlockSource.AUTO,
    state: RotationBlockState = RotationBlockState.UNCONFIRMED,
    starts_new_stint: bool = False,
) -> RotationBlockRecord:
    return RotationBlockRecord(
        slot_id=slot_id,
        block_start_utc=start_utc,
        rotation_id=rotation_id,
        server_id=100,
        user_id=user_id,
        source=source,
        state=state,
        starts_new_stint=starts_new_stint,
        created_at=_utc(0, 0),
        updated_at=_utc(0, 0),
    )


def _team(*, rotation_id: UUID, name: str, sort_order: int, team_id: UUID | None = None) -> RotationTeamRecord:
    return RotationTeamRecord(
        id=team_id or uuid4(),
        rotation_id=rotation_id,
        name=name,
        sort_order=sort_order,
        created_at=_utc(0, 0),
        updated_at=_utc(0, 0),
    )


def _slot(
    *,
    rotation_id: UUID,
    team_id: UUID,
    name: str,
    sort_order: int,
    slot_id: UUID | None = None,
) -> RotationSlotRecord:
    return RotationSlotRecord(
        id=slot_id or uuid4(),
        rotation_id=rotation_id,
        team_id=team_id,
        name=name,
        sort_order=sort_order,
        seeded_user_id=None,
        seeded_block_count=None,
        priority_user_ids=(),
        created_at=_utc(0, 0),
        updated_at=_utc(0, 0),
    )


def _fill(
    *,
    rotation_id: UUID,
    slot_id: UUID,
    gap_start_utc: datetime,
    gap_end_utc: datetime,
    holder_user_id: int | None = None,
    status: RotationFillStatus = RotationFillStatus.ACTIVE,
) -> RotationFillRequestRecord:
    return RotationFillRequestRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        slot_id=slot_id,
        holder_user_id=holder_user_id,
        requested_by_user_id=holder_user_id,
        reason=RotationFillReason.COVER_REQUESTED if holder_user_id is not None else RotationFillReason.SHIFT_DROPPED,
        gap_start_utc=gap_start_utc,
        gap_end_utc=gap_end_utc,
        current_target_block_utc=gap_start_utc,
        status=status,
        pinged_user_ids=(),
        next_ping_at=None,
        prompt_message_id=None,
        created_at=_utc(0, 0),
        updated_at=_utc(0, 0),
    )


def test_resolve_utc_now_and_window_helpers():
    assert resolve_utc_now().tzinfo is UTC
    offset_ts = datetime(2026, 12, 22, 1, 12, 0, tzinfo=timezone(timedelta(hours=-5)))
    assert resolve_utc_now(curr_time=offset_ts) == _utc(6, 12)

    assert compute_auto_schedule_start_utc(now_utc=_utc(6, 0)) == _utc(6, 30)
    assert compute_auto_schedule_start_utc(now_utc=_utc(6, 12)) == _utc(6, 30)
    assert compute_auto_schedule_start_utc(now_utc=_utc(6, 14, 59, 999999)) == _utc(6, 30)
    assert compute_auto_schedule_start_utc(now_utc=_utc(6, 15, 0)) == _utc(7, 0)
    assert compute_auto_schedule_start_utc(now_utc=_utc(6, 16, 0)) == _utc(7, 0)
    assert compute_auto_schedule_start_utc(now_utc=_utc(6, 29, 59)) == _utc(7, 0)
    assert compute_auto_schedule_start_utc(now_utc=_utc(6, 30, 0)) == _utc(7, 0)
    assert compute_auto_schedule_start_utc(now_utc=_utc(6, 45, 0)) == _utc(7, 30)
    assert compute_auto_schedule_start_utc(now_utc=offset_ts) == _utc(6, 30)

    assert compute_target_horizon_end_utc(now_utc=_utc(6, 12)) == _utc(6, 0) + timedelta(hours=24)
    assert compute_lookback_start_utc(now_utc=_utc(20, 12)) == _utc(2, 0)

    assert is_block_imminent_or_active(block_start_utc=_utc(6, 0), now_utc=_utc(6, 16)) is True
    assert is_block_imminent_or_active(block_start_utc=_utc(6, 30), now_utc=_utc(6, 16)) is True
    assert is_block_imminent_or_active(block_start_utc=_utc(7, 0), now_utc=_utc(6, 16)) is False
    assert is_block_imminent_or_active(block_start_utc=_utc(5, 30), now_utc=_utc(6, 16)) is False

    assert is_block_auto_schedulable(block_start_utc=_utc(6, 30), now_utc=_utc(6, 16)) is False
    assert is_block_auto_schedulable(block_start_utc=_utc(7, 0), now_utc=_utc(6, 16)) is True

    assert is_horizon_replenish_due(horizon_end_utc=None, now_utc=_utc(6, 0)) is True
    assert is_horizon_replenish_due(horizon_end_utc=_utc(24, 0), now_utc=_utc(6, 0)) is True
    assert is_horizon_replenish_due(horizon_end_utc=_utc(24, 30), now_utc=_utc(6, 0)) is False
    bad_now: Any = "2026-12-22T06:00:00Z"
    with pytest.raises(TypeError, match="Expected datetime"):
        is_horizon_replenish_due(horizon_end_utc=None, now_utc=bad_now)


def test_iter_30m_blocks_and_gap_span_validation():
    assert iter_30m_blocks(start_utc=_utc(6, 0), end_utc=_utc(6, 0)) == ()
    assert iter_30m_blocks(start_utc=_utc(6, 0), end_utc=_utc(7, 30)) == (
        _utc(6, 0),
        _utc(6, 30),
        _utc(7, 0),
    )

    with pytest.raises(ValueError, match="end_utc must be on or after start_utc"):
        iter_30m_blocks(start_utc=_utc(7, 0), end_utc=_utc(6, 30))
    with pytest.raises(ValueError, match="start_utc must align"):
        iter_30m_blocks(start_utc=_utc(6, 10), end_utc=_utc(7, 0))

    span = BlockGapSpan(start_utc=_utc(6, 0), end_utc=_utc(7, 30))
    assert span.block_count == 3
    with pytest.raises(ValueError, match="end_utc must be after start_utc"):
        BlockGapSpan(start_utc=_utc(6, 0), end_utc=_utc(6, 0))


def test_project_full_30m_blocks_handles_partial_and_touching_intervals():
    intervals = (
        UtcAvailabilityInterval(start_utc=_utc(6, 0), end_utc=_utc(7, 15)),
        UtcAvailabilityInterval(start_utc=_utc(8, 15), end_utc=_utc(9, 0)),
        UtcAvailabilityInterval(start_utc=_utc(10, 5), end_utc=_utc(10, 25)),
        # Touching split intervals that together cover 11:00-11:30.
        UtcAvailabilityInterval(start_utc=_utc(11, 15), end_utc=_utc(11, 30)),
        UtcAvailabilityInterval(start_utc=_utc(11, 0), end_utc=_utc(11, 15)),
    )
    projected = project_full_30m_blocks(
        intervals=intervals,
        start_utc=_utc(6, 0),
        end_utc=_utc(12, 0),
    )
    assert projected == frozenset({_utc(6, 0), _utc(6, 30), _utc(8, 30), _utc(11, 0)})

    # Clipping excludes blocks extending past the requested window.
    clipped = project_full_30m_blocks(
        intervals=(UtcAvailabilityInterval(start_utc=_utc(6, 0), end_utc=_utc(8, 0)),),
        start_utc=_utc(6, 30),
        end_utc=_utc(7, 30),
    )
    assert clipped == frozenset({_utc(6, 30), _utc(7, 0)})

    assert project_full_30m_blocks(intervals=(), start_utc=_utc(6, 0), end_utc=_utc(7, 0)) == frozenset()
    assert project_full_30m_blocks(intervals=intervals, start_utc=_utc(6, 0), end_utc=_utc(6, 0)) == frozenset()


def test_resolve_fill_ping_target_block():
    # Less than 15 minutes remaining in the entire opening skips pings.
    assert (
        resolve_fill_ping_target_block(gap_start_utc=_utc(8, 0), gap_end_utc=_utc(8, 30), now_utc=_utc(8, 20)) is None
    )
    assert (
        resolve_fill_ping_target_block(gap_start_utc=_utc(8, 0), gap_end_utc=_utc(8, 30), now_utc=_utc(8, 16)) is None
    )

    # Exact 15 minutes remaining still pings the current block.
    assert resolve_fill_ping_target_block(
        gap_start_utc=_utc(8, 0), gap_end_utc=_utc(8, 30), now_utc=_utc(8, 15)
    ) == _utc(8, 0)
    assert resolve_fill_ping_target_block(
        gap_start_utc=_utc(8, 0), gap_end_utc=_utc(9, 0), now_utc=_utc(8, 10)
    ) == _utc(8, 0)

    # Under 15 minutes left in current block but >= 15m left in total gap rolls target to next block.
    assert resolve_fill_ping_target_block(
        gap_start_utc=_utc(8, 0), gap_end_utc=_utc(9, 0), now_utc=_utc(8, 20)
    ) == _utc(8, 30)

    # Future imminent gap targets gap_start directly.
    assert resolve_fill_ping_target_block(
        gap_start_utc=_utc(8, 30), gap_end_utc=_utc(9, 0), now_utc=_utc(8, 16)
    ) == _utc(8, 30)


def test_derive_shift_runs_and_stint_counters():
    rot_id = uuid4()
    slot_id = uuid4()
    blocks = (
        _block(
            rotation_id=rot_id,
            slot_id=slot_id,
            start_utc=_utc(6, 0),
            source=RotationBlockSource.AUTO,
            state=RotationBlockState.CONFIRMED,
        ),
        _block(
            rotation_id=rot_id,
            slot_id=slot_id,
            start_utc=_utc(6, 30),
            source=RotationBlockSource.CLAIM,
            state=RotationBlockState.CONFIRMED,
        ),
        _block(
            rotation_id=rot_id,
            slot_id=slot_id,
            start_utc=_utc(7, 0),
            source=RotationBlockSource.CLAIM,
            state=RotationBlockState.CONFIRMED,
            starts_new_stint=True,
        ),
        _block(
            rotation_id=rot_id,
            slot_id=slot_id,
            start_utc=_utc(7, 30),
            source=RotationBlockSource.AUTO,
            state=RotationBlockState.UNCONFIRMED,
        ),
    )

    split_runs = derive_shift_runs(blocks=blocks, split_on_new_stint=True)
    assert len(split_runs) == 3
    assert (split_runs[0].start_utc, split_runs[0].end_utc, split_runs[0].sources) == (
        _utc(6, 0),
        _utc(7, 0),
        (RotationBlockSource.AUTO, RotationBlockSource.CLAIM),
    )
    assert (split_runs[1].start_utc, split_runs[1].end_utc, split_runs[1].state) == (
        _utc(7, 0),
        _utc(7, 30),
        RotationBlockState.CONFIRMED,
    )
    assert (split_runs[2].start_utc, split_runs[2].end_utc, split_runs[2].state) == (
        _utc(7, 30),
        _utc(8, 0),
        RotationBlockState.UNCONFIRMED,
    )

    merged_runs = derive_shift_runs(blocks=blocks, split_on_new_stint=False)
    assert len(merged_runs) == 2
    assert (merged_runs[0].start_utc, merged_runs[0].end_utc) == (_utc(6, 0), _utc(7, 30))

    by_start = {blk.block_start_utc: blk for blk in blocks}
    # Preceding count stops AFTER including the block marked starts_new_stint=True (07:00).
    assert count_preceding_stint_blocks(slot_blocks_by_start=by_start, user_id=10, before_block_utc=_utc(8, 0)) == 2
    # Following count stops BEFORE a block marked starts_new_stint=True (07:00).
    assert count_following_stint_blocks(slot_blocks_by_start=by_start, user_id=10, after_block_utc=_utc(6, 0)) == 1
    assert count_following_stint_blocks(slot_blocks_by_start=by_start, user_id=10, after_block_utc=_utc(7, 0)) == 1

    with pytest.raises(ValueError, match="Duplicate block"):
        derive_shift_runs(blocks=(blocks[0], blocks[0]))


def test_compute_open_block_gaps_and_build_claimable_gaps():
    open_gaps = compute_open_block_gaps(
        start_utc=_utc(6, 0),
        end_utc=_utc(9, 0),
        occupied_block_starts=(_utc(6, 30), _utc(7, 0), _utc(8, 30)),
    )
    assert [(gap.start_utc, gap.end_utc) for gap in open_gaps] == [
        (_utc(6, 0), _utc(6, 30)),
        (_utc(7, 30), _utc(8, 30)),
    ]

    rot_id = uuid4()
    team_1 = _team(rotation_id=rot_id, name="Team 1", sort_order=1)
    slot_a = _slot(rotation_id=rot_id, team_id=team_1.id, name="Top", sort_order=1)
    slot_b = _slot(rotation_id=rot_id, team_id=team_1.id, name="Bottom", sort_order=2)
    slot_c = _slot(rotation_id=rot_id, team_id=team_1.id, name="Future", sort_order=3)

    cover_fill = _fill(
        rotation_id=rot_id,
        slot_id=slot_a.id,
        gap_start_utc=_utc(6, 0),
        gap_end_utc=_utc(7, 30),
        holder_user_id=10,
    )
    open_fill = _fill(
        rotation_id=rot_id,
        slot_id=slot_b.id,
        gap_start_utc=_utc(6, 30),
        gap_end_utc=_utc(7, 30),
        holder_user_id=None,
    )
    blocks = (
        # Slot A: Needs Cover spanning 06:00-07:30, then confirmed.
        _block(
            rotation_id=rot_id,
            slot_id=slot_a.id,
            start_utc=_utc(6, 0),
            user_id=10,
            state=RotationBlockState.NEEDS_COVER,
        ),
        _block(
            rotation_id=rot_id,
            slot_id=slot_a.id,
            start_utc=_utc(6, 30),
            user_id=10,
            state=RotationBlockState.NEEDS_COVER,
        ),
        _block(
            rotation_id=rot_id,
            slot_id=slot_a.id,
            start_utc=_utc(7, 0),
            user_id=10,
            state=RotationBlockState.NEEDS_COVER,
        ),
        _block(
            rotation_id=rot_id, slot_id=slot_a.id, start_utc=_utc(7, 30), user_id=11, state=RotationBlockState.CONFIRMED
        ),
        # Slot B: Confirmed at 06:00, OPEN imminent at 06:30-07:30, confirmed at 07:30.
        _block(
            rotation_id=rot_id, slot_id=slot_b.id, start_utc=_utc(6, 0), user_id=12, state=RotationBlockState.CONFIRMED
        ),
        _block(
            rotation_id=rot_id, slot_id=slot_b.id, start_utc=_utc(7, 30), user_id=13, state=RotationBlockState.CONFIRMED
        ),
        # Slot C: Confirmed during active+imminent (06:00 and 06:30), OPEN only at 07:00 (>15m away).
        _block(
            rotation_id=rot_id, slot_id=slot_c.id, start_utc=_utc(6, 0), user_id=14, state=RotationBlockState.CONFIRMED
        ),
        _block(
            rotation_id=rot_id, slot_id=slot_c.id, start_utc=_utc(6, 30), user_id=14, state=RotationBlockState.CONFIRMED
        ),
    )

    # At 06:16, active/imminent window is [06:00, 07:00).
    gaps = build_claimable_gaps(
        teams=(team_1,),
        slots=(slot_a, slot_b, slot_c),
        blocks=blocks,
        active_fill_requests=(cover_fill, open_fill),
        horizon_end_utc=_utc(9, 0),
        now_utc=_utc(6, 16),
    )
    assert len(gaps) == 2
    assert (
        gaps[0].slot_id,
        gaps[0].gap_start_utc,
        gaps[0].gap_end_utc,
        gaps[0].is_needs_cover,
        gaps[0].fill_request_id,
    ) == (
        slot_a.id,
        _utc(6, 0),
        _utc(7, 30),
        True,
        cover_fill.id,
    )
    assert (
        gaps[1].slot_id,
        gaps[1].gap_start_utc,
        gaps[1].gap_end_utc,
        gaps[1].is_needs_cover,
        gaps[1].fill_request_id,
    ) == (
        slot_b.id,
        _utc(6, 30),
        _utc(7, 30),
        False,
        open_fill.id,
    )

    with pytest.raises(ValueError, match="unknown team"):
        build_claimable_gaps(
            teams=(),
            slots=(slot_a,),
            blocks=(),
            active_fill_requests=(),
            horizon_end_utc=_utc(9, 0),
            now_utc=_utc(6, 16),
        )

    with pytest.raises(ValueError, match="Duplicate team id"):
        build_claimable_gaps(
            teams=(team_1, team_1),
            slots=(slot_a,),
            blocks=(),
            active_fill_requests=(),
            horizon_end_utc=_utc(9, 0),
            now_utc=_utc(6, 16),
        )

    with pytest.raises(ValueError, match="Duplicate slot id"):
        build_claimable_gaps(
            teams=(team_1,),
            slots=(slot_a, slot_a),
            blocks=(),
            active_fill_requests=(),
            horizon_end_utc=_utc(9, 0),
            now_utc=_utc(6, 16),
        )

    # Off-grid occupied timestamp is rejected instead of silently ignored.
    with pytest.raises(ValueError, match="occupied_block_starts"):
        compute_open_block_gaps(
            start_utc=_utc(6, 0),
            end_utc=_utc(7, 0),
            occupied_block_starts=(_utc(6, 10),),
        )

    # Merged open span still matches an active fill request starting after the span's first tick,
    # non-UTC offsets are normalized, closed fill requests are ignored, and adjacent NEEDS_COVER
    # spans for different holders stay split.
    offset_start = (_utc(6, 30)).astimezone(timezone(timedelta(hours=-5)))
    offset_end = (_utc(7, 0)).astimezone(timezone(timedelta(hours=-5)))
    later_open_fill = _fill(
        rotation_id=rot_id,
        slot_id=slot_a.id,
        gap_start_utc=offset_start,
        gap_end_utc=offset_end,
        holder_user_id=None,
    )
    closed_fill = _fill(
        rotation_id=rot_id,
        slot_id=slot_a.id,
        gap_start_utc=_utc(6, 0),
        gap_end_utc=_utc(6, 30),
        holder_user_id=None,
        status=RotationFillStatus.CANCELLED,
    )
    adj_blocks = (
        _block(
            rotation_id=rot_id,
            slot_id=slot_b.id,
            start_utc=_utc(6, 0),
            user_id=10,
            state=RotationBlockState.NEEDS_COVER,
        ),
        _block(
            rotation_id=rot_id,
            slot_id=slot_b.id,
            start_utc=_utc(6, 30),
            user_id=11,
            state=RotationBlockState.NEEDS_COVER,
        ),
    )
    edge_gaps = build_claimable_gaps(
        teams=(team_1,),
        slots=(slot_a, slot_b),
        blocks=adj_blocks,
        active_fill_requests=(closed_fill, later_open_fill),
        horizon_end_utc=_utc(8, 0),
        now_utc=_utc(6, 16),
    )
    assert len(edge_gaps) == 3
    # Slot A merged [06:00, 08:00) picks up the active fill on [06:30, 07:00), ignoring the cancelled one.
    assert (
        edge_gaps[0].slot_id,
        edge_gaps[0].gap_start_utc,
        edge_gaps[0].gap_end_utc,
        edge_gaps[0].fill_request_id,
    ) == (
        slot_a.id,
        _utc(6, 0),
        _utc(8, 0),
        later_open_fill.id,
    )
    # Slot B adjacent NEEDS_COVER blocks for users 10 and 11 stay as two distinct descriptors.
    assert (
        edge_gaps[1].slot_id,
        edge_gaps[1].gap_start_utc,
        edge_gaps[1].gap_end_utc,
        edge_gaps[1].is_needs_cover,
    ) == (
        slot_b.id,
        _utc(6, 0),
        _utc(6, 30),
        True,
    )
    assert (
        edge_gaps[2].slot_id,
        edge_gaps[2].gap_start_utc,
        edge_gaps[2].gap_end_utc,
        edge_gaps[2].is_needs_cover,
    ) == (
        slot_b.id,
        _utc(6, 30),
        _utc(7, 0),
        True,
    )

    # At 06:12 (scan_end=06:30), an occupied 06:00 block excludes an open 06:30 block (>15m away).
    assert (
        build_claimable_gaps(
            teams=(team_1,),
            slots=(slot_a,),
            blocks=(
                _block(
                    rotation_id=rot_id,
                    slot_id=slot_a.id,
                    start_utc=_utc(6, 0),
                    user_id=10,
                    state=RotationBlockState.CONFIRMED,
                ),
            ),
            active_fill_requests=(),
            horizon_end_utc=_utc(9, 0),
            now_utc=_utc(6, 12),
        )
        == ()
    )

    # Expired horizon at or before current_block returns no claimable gaps.
    assert (
        build_claimable_gaps(
            teams=(team_1,),
            slots=(slot_a,),
            blocks=(),
            active_fill_requests=(),
            horizon_end_utc=_utc(6, 0),
            now_utc=_utc(6, 12),
        )
        == ()
    )


def test_index_opt_out_blocks_by_user_normalizes_and_validates():
    rot_id = uuid4()
    offset_ts = _utc(7, 30).astimezone(timezone(timedelta(hours=-5)))
    indexed = index_opt_out_blocks_by_user(
        opt_outs=(
            RotationOptOutRecord(
                rotation_id=rot_id,
                user_id=1,
                block_start_utc=offset_ts,
                reason=RotationOptOutReason.COVER_REQUESTED,
                created_at=_utc(0, 0),
            ),
            RotationOptOutRecord(
                rotation_id=rot_id,
                user_id=1,
                block_start_utc=_utc(7, 30),
                reason=RotationOptOutReason.CHECKIN_DECLINED,
                created_at=_utc(0, 0),
            ),
            RotationOptOutRecord(
                rotation_id=rot_id,
                user_id=2,
                block_start_utc=_utc(8, 0),
                reason=RotationOptOutReason.SHIFT_DROPPED,
                created_at=_utc(0, 0),
            ),
        )
    )
    assert indexed == {
        1: frozenset({_utc(7, 30)}),
        2: frozenset({_utc(8, 0)}),
    }
    with pytest.raises(ValueError, match=r"opt_out\.block_start_utc"):
        index_opt_out_blocks_by_user(
            opt_outs=(
                RotationOptOutRecord(
                    rotation_id=rot_id,
                    user_id=1,
                    block_start_utc=_utc(7, 10),
                    reason=RotationOptOutReason.COVER_REQUESTED,
                    created_at=_utc(0, 0),
                ),
            )
        )
