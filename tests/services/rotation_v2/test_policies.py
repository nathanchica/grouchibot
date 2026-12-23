"""Unit tests for pure domain policy guards in `services.rotation_v2.policies`."""

from datetime import UTC, datetime, timedelta, timezone

import pytest

from services.rotation_v2.constants import (
    MAX_ROTATION_TEAMS,
    MAX_SHIFT_BLOCKS,
    MAX_SHIFT_DURATION_HOURS,
    MAX_SLOT_PRIORITIES,
    MAX_TEAM_SLOTS,
    ROTATION_MAX_LEADERS,
    ROTATION_MAX_MEMBERS,
)
from services.rotation_v2.errors import RotationLastSlotTargetKind, RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.policies import (
    ensure_alias_not_reserved,
    ensure_has_slots_to_start,
    ensure_leader_capacity,
    ensure_member_capacity,
    ensure_not_last_slot_while_running,
    ensure_seed_block_count_within_limit,
    ensure_shift_duration_within_limit,
    ensure_slot_capacity,
    ensure_slot_priority_capacity,
    ensure_team_capacity,
)


def _utc(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 19, hour, minute, 0, tzinfo=UTC)


def test_alias_shift_and_seed_policies():
    assert ensure_alias_not_reserved(alias="  Map1 ") == "map1"
    with pytest.raises(RotationV2ServiceError) as exc_info:
        ensure_alias_not_reserved(alias="  COVER ")
    assert exc_info.value.code is RotationV2ErrorCode.ALIAS_RESERVED
    assert exc_info.value.context.alias == "cover"

    start = _utc(0, 0)
    ensure_shift_duration_within_limit(start_utc=start, end_utc=start + timedelta(hours=MAX_SHIFT_DURATION_HOURS))
    # Naive and offset-aware timestamps normalize cleanly to UTC.
    naive_start = datetime(2026, 12, 19, 6, 0, 0)
    offset_end = datetime(2026, 12, 19, 3, 0, 0, tzinfo=timezone(timedelta(hours=-5)))
    ensure_shift_duration_within_limit(start_utc=naive_start, end_utc=offset_end)
    for bad_end in (start, start - timedelta(minutes=30)):
        with pytest.raises(ValueError, match="end_utc must be after start_utc"):
            ensure_shift_duration_within_limit(start_utc=start, end_utc=bad_end)
    with pytest.raises(RotationV2ServiceError) as exc_info:
        ensure_shift_duration_within_limit(
            start_utc=start,
            end_utc=start + timedelta(hours=MAX_SHIFT_DURATION_HOURS, minutes=30),
        )
    assert exc_info.value.code is RotationV2ErrorCode.SHIFT_DURATION_EXCEEDED

    assert ensure_seed_block_count_within_limit(block_count=1) == 1
    assert ensure_seed_block_count_within_limit(block_count=MAX_SHIFT_BLOCKS) == MAX_SHIFT_BLOCKS
    for bad_int in (0, -1, MAX_SHIFT_BLOCKS + 1):
        with pytest.raises(RotationV2ServiceError) as exc_info:
            ensure_seed_block_count_within_limit(block_count=bad_int)
        assert exc_info.value.code is RotationV2ErrorCode.SEED_BLOCK_COUNT_INVALID
        assert exc_info.value.context.block_count == bad_int
    for bad_bool in (True, False):
        with pytest.raises(RotationV2ServiceError) as exc_info:
            ensure_seed_block_count_within_limit(block_count=bad_bool)
        assert exc_info.value.code is RotationV2ErrorCode.SEED_BLOCK_COUNT_INVALID
        assert exc_info.value.context.block_count is None


def test_capacity_and_lifecycle_policies():
    ensure_member_capacity(current_count=ROTATION_MAX_MEMBERS - 1, added_count=1)
    ensure_member_capacity(current_count=ROTATION_MAX_MEMBERS, added_count=0)
    with pytest.raises(RotationV2ServiceError) as exc_info:
        ensure_member_capacity(current_count=ROTATION_MAX_MEMBERS, added_count=1)
    assert exc_info.value.code is RotationV2ErrorCode.MEMBER_CAPACITY_REACHED

    ensure_leader_capacity(current_count=ROTATION_MAX_LEADERS - 1, added_count=1)
    with pytest.raises(RotationV2ServiceError) as exc_info:
        ensure_leader_capacity(current_count=ROTATION_MAX_LEADERS, added_count=1)
    assert exc_info.value.code is RotationV2ErrorCode.LEADER_CAPACITY_REACHED

    ensure_team_capacity(current_count=MAX_ROTATION_TEAMS - 1)
    with pytest.raises(RotationV2ServiceError) as exc_info:
        ensure_team_capacity(current_count=MAX_ROTATION_TEAMS)
    assert exc_info.value.code is RotationV2ErrorCode.TEAM_CAPACITY_REACHED

    ensure_slot_capacity(current_count=MAX_TEAM_SLOTS - 1, team_name="Team 1")
    with pytest.raises(RotationV2ServiceError) as exc_info:
        ensure_slot_capacity(current_count=MAX_TEAM_SLOTS, team_name="Team 1")
    assert exc_info.value.code is RotationV2ErrorCode.SLOT_CAPACITY_REACHED
    assert exc_info.value.context.team_name == "Team 1"

    ensure_slot_priority_capacity(requested_count=0)
    ensure_slot_priority_capacity(requested_count=MAX_SLOT_PRIORITIES)
    with pytest.raises(RotationV2ServiceError) as exc_info:
        ensure_slot_priority_capacity(requested_count=MAX_SLOT_PRIORITIES + 1)
    assert exc_info.value.code is RotationV2ErrorCode.PRIORITY_CAPACITY_REACHED

    ensure_has_slots_to_start(slot_count=1)
    with pytest.raises(RotationV2ServiceError) as exc_info:
        ensure_has_slots_to_start(slot_count=0)
    assert exc_info.value.code is RotationV2ErrorCode.NO_SLOTS_CONFIGURED

    # Stopped rotations can remove their last remaining slot/team freely.
    ensure_not_last_slot_while_running(
        is_running=False,
        remaining_slot_count=0,
        target_kind=RotationLastSlotTargetKind.SLOT,
    )
    ensure_not_last_slot_while_running(
        is_running=True,
        remaining_slot_count=1,
        target_kind=RotationLastSlotTargetKind.TEAM,
    )
    with pytest.raises(RotationV2ServiceError) as exc_info:
        ensure_not_last_slot_while_running(
            is_running=True,
            remaining_slot_count=0,
            target_kind=RotationLastSlotTargetKind.TEAM,
        )
    assert exc_info.value.code is RotationV2ErrorCode.LAST_SLOTTED_TEAM_RUNNING
    with pytest.raises(RotationV2ServiceError) as exc_info:
        ensure_not_last_slot_while_running(
            is_running=True,
            remaining_slot_count=0,
            target_kind=RotationLastSlotTargetKind.SLOT,
        )
    assert exc_info.value.code is RotationV2ErrorCode.LAST_SLOT_RUNNING


def test_policy_optional_context_metadata():
    with pytest.raises(RotationV2ServiceError) as exc_info:
        ensure_member_capacity(current_count=ROTATION_MAX_MEMBERS, added_count=1, alias="main")
    assert exc_info.value.context.alias == "main"

    with pytest.raises(RotationV2ServiceError) as exc_info:
        ensure_leader_capacity(current_count=ROTATION_MAX_LEADERS, added_count=1, alias="main")
    assert exc_info.value.context.alias == "main"

    with pytest.raises(RotationV2ServiceError) as exc_info:
        ensure_team_capacity(current_count=MAX_ROTATION_TEAMS, alias="main")
    assert exc_info.value.context.alias == "main"

    with pytest.raises(RotationV2ServiceError) as exc_info:
        ensure_slot_capacity(current_count=MAX_TEAM_SLOTS, team_name="ch19", alias="main")
    assert exc_info.value.context.alias == "main"
    assert exc_info.value.context.team_name == "ch19"

    with pytest.raises(RotationV2ServiceError) as exc_info:
        ensure_not_last_slot_while_running(
            is_running=True,
            remaining_slot_count=0,
            target_kind=RotationLastSlotTargetKind.TEAM,
            alias="main",
            team_name="ch19",
        )
    assert exc_info.value.context.alias == "main"
    assert exc_info.value.context.team_name == "ch19"

    with pytest.raises(RotationV2ServiceError) as exc_info:
        ensure_not_last_slot_while_running(
            is_running=True,
            remaining_slot_count=0,
            target_kind=RotationLastSlotTargetKind.SLOT,
            alias="main",
            team_name="ch19",
            slot_name="Top",
        )
    assert exc_info.value.context.alias == "main"
    assert exc_info.value.context.team_name == "ch19"
    assert exc_info.value.context.slot_name == "Top"

    with pytest.raises(RotationV2ServiceError) as exc_info:
        ensure_has_slots_to_start(slot_count=0, alias="main")
    assert exc_info.value.code is RotationV2ErrorCode.NO_SLOTS_CONFIGURED
    assert exc_info.value.context.alias == "main"
