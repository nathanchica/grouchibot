"""Unit tests for `services.rotation_v2.shift_helpers`."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from data.rotation_v2.constants import (
    RotationAccess,
    RotationBlockSource,
    RotationBlockState,
    RotationStatus,
    RotationWakeKind,
)
from data.rotation_v2.types import RotationBlockRecord, RotationRecord
from services.rotation_v2.errors import (
    RotationDurationErrorReason,
    RotationV2ErrorCode,
    RotationV2ServiceError,
)
from services.rotation_v2.shift_helpers import (
    ParsedCoverDuration,
    ParsedRotationWhen,
    needs_timezone_for_cover_inputs,
    parse_claim_duration_blocks,
    parse_cover_duration,
    parse_rotation_when,
    parse_shift_duration_blocks,
    require_slot_meta_in_uow,
    revert_returning_tail_to_unconfirmed_in_uow,
    walk_contiguous_user_shift_blocks,
)

BASE = datetime(2026, 12, 23, 0, 0, 0, tzinfo=UTC)


def _utc(hour: int, minute: int = 0) -> datetime:
    return BASE + timedelta(hours=hour, minutes=minute)


def _rotation(*, horizon_end_utc: datetime | None = None) -> RotationRecord:
    return RotationRecord(
        id=uuid4(),
        server_id=100,
        channel_id=200,
        name="Main",
        alias="main",
        access=RotationAccess.PUBLIC,
        description=None,
        role_id=None,
        status=RotationStatus.RUNNING,
        horizon_end_utc=horizon_end_utc or _utc(24, 0),
        sticky_message_id=None,
        started_at=_utc(0, 0),
        created_by=1,
        created_at=_utc(0, 0),
        updated_at=_utc(0, 0),
    )


def _block(
    rotation_id: UUID,
    slot_id: UUID,
    user_id: int,
    start_utc: datetime,
    *,
    state: RotationBlockState = RotationBlockState.CONFIRMED,
    starts_new_stint: bool = False,
) -> RotationBlockRecord:
    return RotationBlockRecord(
        slot_id=slot_id,
        block_start_utc=start_utc,
        rotation_id=rotation_id,
        server_id=100,
        user_id=user_id,
        source=RotationBlockSource.AUTO,
        state=state,
        starts_new_stint=starts_new_stint,
        created_at=_utc(0, 0),
        updated_at=_utc(0, 0),
    )


def test_parsed_dtos_validate_invariants():
    parsed_when = ParsedRotationWhen(target_utc=_utc(8, 12), block_start_utc=_utc(8, 0), is_now=False)
    assert parsed_when.block_start_utc == _utc(8, 0)

    assert ParsedCoverDuration(block_count=None, cover_all=True).cover_all is True
    assert ParsedCoverDuration(block_count=2, cover_all=False).block_count == 2

    with pytest.raises(ValueError, match="None"):
        ParsedCoverDuration(block_count=1, cover_all=True)
    with pytest.raises(ValueError, match="positive integer"):
        ParsedCoverDuration(block_count=None, cover_all=False)
    with pytest.raises(ValueError, match="positive integer"):
        ParsedCoverDuration(block_count=True, cover_all=False)
    with pytest.raises(ValueError, match="between 1 and 36"):
        ParsedCoverDuration(block_count=37, cover_all=False)


def test_needs_timezone_for_cover_inputs():
    assert needs_timezone_for_cover_inputs(raw_when=None, raw_duration=None) is False
    assert needs_timezone_for_cover_inputs(raw_when="  NOW ", raw_duration="1h") is False
    assert needs_timezone_for_cover_inputs(raw_when="now", raw_duration="all") is False
    assert needs_timezone_for_cover_inputs(raw_when="now", raw_duration="until 9:00") is True
    assert needs_timezone_for_cover_inputs(raw_when="8:30", raw_duration="all") is True
    assert needs_timezone_for_cover_inputs(raw_when="in 1h", raw_duration=None) is True


def test_parse_rotation_when_now_relative_and_current_block_snap():
    now = _utc(8, 12)
    res_now = parse_rotation_when(raw_when=None, now_utc=now, timezone=None)
    assert res_now.is_now is True
    assert res_now.block_start_utc == _utc(8, 0)

    with pytest.raises(ValueError, match="timezone is required"):
        parse_rotation_when(raw_when="8:30", now_utc=now, timezone=None)

    # Typing "8:10" during 8:00-8:30 snaps to today's active 8:00 block instead of wrapping to tomorrow.
    res_clock = parse_rotation_when(raw_when="8:10", now_utc=now, timezone="UTC")
    assert res_clock.is_now is False
    assert res_clock.target_utc == _utc(8, 10)
    assert res_clock.block_start_utc == _utc(8, 0)

    # Relative "in 45m" anchors at real now (8:12 + 45m = 8:57 -> snaps to 8:30).
    res_rel = parse_rotation_when(raw_when="in 45m", now_utc=now, timezone="UTC")
    assert res_rel.target_utc == _utc(8, 57)
    assert res_rel.block_start_utc == _utc(8, 30)


def test_parse_cover_duration_all_relative_until_and_errors():
    assert parse_cover_duration(raw_duration=None, start_block_utc=_utc(8, 0)) == ParsedCoverDuration(
        block_count=1,
        cover_all=False,
    )
    assert parse_cover_duration(raw_duration="ALL", start_block_utc=_utc(8, 0)) == ParsedCoverDuration(
        block_count=None,
        cover_all=True,
    )

    # Partial durations round UP to whole 30-minute blocks.
    assert parse_cover_duration(raw_duration="31m", start_block_utc=_utc(8, 0)).block_count == 2
    assert parse_cover_duration(raw_duration="59m", start_block_utc=_utc(8, 0)).block_count == 2
    assert parse_cover_duration(raw_duration="1h", start_block_utc=_utc(8, 0)).block_count == 2

    # "until" resolves midnight crossings relative to start_block_utc and rounds UP to 30m grid.
    midnight = parse_cover_duration(
        raw_duration="until 1:15",
        start_block_utc=_utc(23, 0),
        timezone="UTC",
    )
    assert midnight.block_count == 5  # 23:00 -> 01:30 = 2.5h = 5 blocks

    with pytest.raises(RotationV2ServiceError) as exc_until:
        parse_cover_duration(raw_duration="until", start_block_utc=_utc(8, 0), timezone="UTC")
    assert exc_until.value.code is RotationV2ErrorCode.INVALID_DURATION
    assert exc_until.value.context.duration_reason is RotationDurationErrorReason.INVALID_UNTIL

    with pytest.raises(RotationV2ServiceError) as exc_until_now:
        parse_cover_duration(raw_duration="until now", start_block_utc=_utc(8, 0), timezone="UTC")
    assert exc_until_now.value.context.duration_reason is RotationDurationErrorReason.INVALID_UNTIL

    with pytest.raises(RotationV2ServiceError) as exc_until_rel:
        parse_cover_duration(raw_duration="until in 1h", start_block_utc=_utc(8, 0), timezone="UTC")
    assert exc_until_rel.value.context.duration_reason is RotationDurationErrorReason.INVALID_UNTIL

    with pytest.raises(ValueError, match="timezone is required"):
        parse_cover_duration(raw_duration="until 9:00", start_block_utc=_utc(8, 0), timezone=None)

    with pytest.raises(RotationV2ServiceError) as exc_too_long:
        parse_cover_duration(raw_duration="19h", start_block_utc=_utc(8, 0))
    assert exc_too_long.value.code is RotationV2ErrorCode.SHIFT_DURATION_EXCEEDED

    with pytest.raises(RotationV2ServiceError) as exc_unitless:
        parse_cover_duration(raw_duration="60", start_block_utc=_utc(8, 0))
    assert exc_unitless.value.code is RotationV2ErrorCode.INVALID_DURATION
    assert exc_unitless.value.context.duration_reason is RotationDurationErrorReason.MISSING_UNIT

    with pytest.raises(RotationV2ServiceError) as exc_short:
        parse_cover_duration(raw_duration="10s", start_block_utc=_utc(8, 0))
    assert exc_short.value.context.duration_reason is RotationDurationErrorReason.TOO_SHORT


def test_parse_claim_duration_blocks_floors_partial_overhang():
    assert parse_claim_duration_blocks(raw_duration="30m") == 1
    assert parse_claim_duration_blocks(raw_duration="59m") == 1
    assert parse_claim_duration_blocks(raw_duration="1h 25m") == 2
    assert parse_claim_duration_blocks(raw_duration="18h") == 36

    with pytest.raises(RotationV2ServiceError) as exc_short:
        parse_claim_duration_blocks(raw_duration="29m")
    assert exc_short.value.code is RotationV2ErrorCode.INVALID_DURATION
    assert exc_short.value.context.duration_reason is RotationDurationErrorReason.TOO_SHORT

    with pytest.raises(RotationV2ServiceError) as exc_long:
        parse_claim_duration_blocks(raw_duration="18h 30m")
    assert exc_long.value.code is RotationV2ErrorCode.SHIFT_DURATION_EXCEEDED


def test_parse_shift_duration_blocks_default_roundup_until_and_rejects_all():
    assert parse_shift_duration_blocks(raw_duration=None, start_block_utc=_utc(8, 0)) == 1
    assert parse_shift_duration_blocks(raw_duration="  ", start_block_utc=_utc(8, 0), default_blocks=2) == 2
    assert parse_shift_duration_blocks(raw_duration="31m", start_block_utc=_utc(8, 0)) == 2
    assert parse_shift_duration_blocks(raw_duration="1h", start_block_utc=_utc(8, 0)) == 2
    assert parse_shift_duration_blocks(raw_duration="until 9:15", start_block_utc=_utc(8, 0), timezone="UTC") == 3

    with pytest.raises(RotationV2ServiceError) as exc_all:
        parse_shift_duration_blocks(raw_duration="all", start_block_utc=_utc(8, 0))
    assert exc_all.value.code is RotationV2ErrorCode.INVALID_DURATION
    assert exc_all.value.context.duration_reason is RotationDurationErrorReason.UNPARSEABLE

    with pytest.raises(RotationV2ServiceError) as exc_long:
        parse_shift_duration_blocks(raw_duration="19h", start_block_utc=_utc(8, 0))
    assert exc_long.value.code is RotationV2ErrorCode.SHIFT_DURATION_EXCEEDED

    with pytest.raises(ValueError, match="default_blocks"):
        parse_shift_duration_blocks(raw_duration=None, start_block_utc=_utc(8, 0), default_blocks=0)
    with pytest.raises(ValueError, match="default_blocks"):
        parse_shift_duration_blocks(raw_duration=None, start_block_utc=_utc(8, 0), default_blocks=37)


def test_walk_contiguous_user_shift_blocks_respects_state_and_new_stint():
    rot_id = uuid4()
    slot_id = uuid4()
    blocks = {
        _utc(6, 0): _block(rot_id, slot_id, 1, _utc(6, 0), starts_new_stint=True),
        _utc(6, 30): _block(rot_id, slot_id, 1, _utc(6, 30)),
        _utc(7, 0): _block(rot_id, slot_id, 1, _utc(7, 0), state=RotationBlockState.UNCONFIRMED),
        _utc(7, 30): _block(rot_id, slot_id, 1, _utc(7, 30), starts_new_stint=True),
        _utc(8, 0): _block(rot_id, slot_id, 2, _utc(8, 0)),
    }

    # Starts on a fresh stint head (6:00) and stops before the next starts_new_stint (7:30).
    all_states = walk_contiguous_user_shift_blocks(blocks_by_start=blocks, user_id=1, start_utc=_utc(6, 0))
    assert [b.block_start_utc for b in all_states] == [_utc(6, 0), _utc(6, 30), _utc(7, 0)]

    confirmed_only = walk_contiguous_user_shift_blocks(
        blocks_by_start=blocks,
        user_id=1,
        start_utc=_utc(6, 0),
        allowed_states=(RotationBlockState.CONFIRMED,),
    )
    assert [b.block_start_utc for b in confirmed_only] == [_utc(6, 0), _utc(6, 30)]

    # stop_on_new_stint=False traverses across a stint reset when requested (e.g. Needs Cover spans).
    across_reset = walk_contiguous_user_shift_blocks(
        blocks_by_start={
            _utc(6, 0): _block(rot_id, slot_id, 1, _utc(6, 0), state=RotationBlockState.NEEDS_COVER),
            _utc(6, 30): _block(
                rot_id,
                slot_id,
                1,
                _utc(6, 30),
                state=RotationBlockState.NEEDS_COVER,
                starts_new_stint=True,
            ),
        },
        user_id=1,
        start_utc=_utc(6, 0),
        allowed_states=(RotationBlockState.NEEDS_COVER,),
        stop_on_new_stint=False,
    )
    assert [b.block_start_utc for b in across_reset] == [_utc(6, 0), _utc(6, 30)]


async def test_require_slot_meta_in_uow_returns_match_or_raises_not_found():
    from data.rotation_v2.types import RotationSlotRecord, RotationTeamRecord

    rot_id = uuid4()
    team = RotationTeamRecord(
        id=uuid4(),
        rotation_id=rot_id,
        name="Team 1",
        sort_order=1,
        created_at=_utc(0, 0),
        updated_at=_utc(0, 0),
    )
    slot = RotationSlotRecord(
        id=uuid4(),
        rotation_id=rot_id,
        team_id=team.id,
        name="Top",
        sort_order=1,
        seeded_user_id=None,
        seeded_block_count=None,
        priority_user_ids=(),
        created_at=_utc(0, 0),
        updated_at=_utc(0, 0),
    )
    uow: Any = SimpleNamespace(
        structure=SimpleNamespace(
            list_teams=AsyncMock(return_value=(team,)),
            list_slots=AsyncMock(return_value=(slot,)),
        )
    )
    found_team, found_slot = await require_slot_meta_in_uow(
        uow=uow,
        server_id=100,
        rotation_id=rot_id,
        slot_id=slot.id,
        alias="main",
    )
    assert found_team == "Team 1"
    assert found_slot == slot

    with pytest.raises(RotationV2ServiceError) as exc:
        await require_slot_meta_in_uow(
            uow=uow,
            server_id=100,
            rotation_id=rot_id,
            slot_id=uuid4(),
            alias="main",
        )
    assert exc.value.code is RotationV2ErrorCode.SLOT_NOT_FOUND


async def test_revert_returning_tail_future_vs_imminent():
    rot = _rotation(horizon_end_utc=_utc(16, 0))
    slot_id = uuid4()
    tail_blocks = (
        _block(rot.id, slot_id, 10, _utc(9, 0), state=RotationBlockState.CONFIRMED),
        _block(rot.id, slot_id, 10, _utc(9, 30), state=RotationBlockState.CONFIRMED),
    )
    update_blocks_state = AsyncMock(return_value=tail_blocks)
    uow: Any = SimpleNamespace(
        schedule=SimpleNamespace(
            get_blocks=AsyncMock(return_value=tail_blocks),
            update_blocks_state=update_blocks_state,
        )
    )

    # Future tail (>= auto_start) reverts to UNCONFIRMED and emits CHECKIN_DUE at tail_start - 15m.
    updated, wakes = await revert_returning_tail_to_unconfirmed_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        slot_id=slot_id,
        user_id=10,
        tail_start_utc=_utc(9, 0),
        now_utc=_utc(8, 10),
    )
    assert len(updated) == 2
    assert wakes[0].wake_kind is RotationWakeKind.CHECKIN_DUE
    assert wakes[0].wake_at_utc == _utc(8, 45)
    update_blocks_state.assert_awaited_once()

    # Imminent tail (< auto_start) stays CONFIRMED and emits PLAYTIME_BOUNDARY instead.
    update_blocks_state.reset_mock()
    updated_imm, wakes_imm = await revert_returning_tail_to_unconfirmed_in_uow(
        uow=uow,
        server_id=100,
        locked_rotation=rot,
        slot_id=slot_id,
        user_id=10,
        tail_start_utc=_utc(9, 0),
        now_utc=_utc(8, 50),
    )
    assert updated_imm == ()
    assert wakes_imm[0].wake_kind is RotationWakeKind.PLAYTIME_BOUNDARY
    assert wakes_imm[0].wake_at_utc == _utc(9, 0)
    update_blocks_state.assert_not_awaited()

    # Already-UNCONFIRMED returning tail head emits CHECKIN_DUE even inside the imminent window.
    unconfirmed_uow: Any = SimpleNamespace(
        schedule=SimpleNamespace(
            get_blocks=AsyncMock(
                return_value=(_block(rot.id, slot_id, 10, _utc(7, 0), state=RotationBlockState.UNCONFIRMED),)
            ),
            update_blocks_state=update_blocks_state,
        )
    )
    updated_unconf, wakes_unconf = await revert_returning_tail_to_unconfirmed_in_uow(
        uow=unconfirmed_uow,
        server_id=100,
        locked_rotation=rot,
        slot_id=slot_id,
        user_id=10,
        tail_start_utc=_utc(7, 0),
        now_utc=_utc(6, 48),
    )
    assert updated_unconf == ()
    assert len(wakes_unconf) == 1
    assert wakes_unconf[0].wake_kind is RotationWakeKind.CHECKIN_DUE
    assert wakes_unconf[0].wake_at_utc == _utc(6, 45)
    update_blocks_state.assert_not_awaited()

    # UNCONFIRMED head followed by a contiguous CONFIRMED tail reverts the CONFIRMED blocks too.
    mixed_tail = (
        _block(rot.id, slot_id, 10, _utc(7, 0), state=RotationBlockState.UNCONFIRMED),
        _block(rot.id, slot_id, 10, _utc(7, 30), state=RotationBlockState.CONFIRMED),
        _block(rot.id, slot_id, 10, _utc(8, 0), state=RotationBlockState.CONFIRMED),
    )
    mixed_update = AsyncMock(return_value=mixed_tail[1:])
    mixed_uow: Any = SimpleNamespace(
        schedule=SimpleNamespace(
            get_blocks=AsyncMock(return_value=mixed_tail),
            update_blocks_state=mixed_update,
        )
    )
    updated_mixed, wakes_mixed = await revert_returning_tail_to_unconfirmed_in_uow(
        uow=mixed_uow,
        server_id=100,
        locked_rotation=rot,
        slot_id=slot_id,
        user_id=10,
        tail_start_utc=_utc(7, 0),
        now_utc=_utc(6, 10),
    )
    assert updated_mixed == mixed_tail[1:]
    assert len(wakes_mixed) == 1
    assert wakes_mixed[0].wake_kind is RotationWakeKind.CHECKIN_DUE
    assert wakes_mixed[0].wake_at_utc == _utc(6, 45)
    mixed_update.assert_awaited_once()
    assert mixed_update.await_args is not None
    call_payload = mixed_update.await_args.args[0]
    assert call_payload.block_starts_utc == (_utc(7, 30), _utc(8, 0))
    assert call_payload.new_state is RotationBlockState.UNCONFIRMED
