"""Unit tests for `RotationV2ServiceError` codes, contexts, and constructors."""

from services.errors import ServiceError
from services.rotation_v2.errors import RotationLastSlotTargetKind, RotationV2ErrorCode, RotationV2ServiceError


def test_service_error_constructors_and_codes():
    err = RotationV2ServiceError.alias_reserved(alias="cover")
    assert isinstance(err, ServiceError)
    assert err.code is RotationV2ErrorCode.ALIAS_RESERVED
    assert err.context.alias == "cover"

    shift_err = RotationV2ServiceError.shift_duration_exceeded(max_hours=18)
    assert shift_err.code is RotationV2ErrorCode.SHIFT_DURATION_EXCEEDED
    assert shift_err.context.max_hours == 18

    seed_err = RotationV2ServiceError.seed_block_count_invalid(block_count=40, max_blocks=36)
    assert seed_err.code is RotationV2ErrorCode.SEED_BLOCK_COUNT_INVALID
    assert seed_err.context.block_count == 40
    assert seed_err.context.max_blocks == 36
    assert RotationV2ServiceError.seed_block_count_invalid(block_count=None, max_blocks=36).context.block_count is None

    member_err = RotationV2ServiceError.member_capacity_reached(
        max_limit=1000,
        current_count=999,
        requested_count=2,
    )
    assert member_err.code is RotationV2ErrorCode.MEMBER_CAPACITY_REACHED
    assert member_err.context.requested_count == 2

    leader_err = RotationV2ServiceError.leader_capacity_reached(
        max_limit=25,
        current_count=24,
        requested_count=2,
    )
    assert leader_err.code is RotationV2ErrorCode.LEADER_CAPACITY_REACHED

    team_err = RotationV2ServiceError.team_capacity_reached(max_limit=25, current_count=25)
    assert team_err.code is RotationV2ErrorCode.TEAM_CAPACITY_REACHED

    slot_err = RotationV2ServiceError.slot_capacity_reached(max_limit=25, current_count=25, team_name="Team 1")
    assert slot_err.code is RotationV2ErrorCode.SLOT_CAPACITY_REACHED
    assert slot_err.context.team_name == "Team 1"

    prio_err = RotationV2ServiceError.priority_capacity_reached(max_limit=25, requested_count=26)
    assert prio_err.code is RotationV2ErrorCode.PRIORITY_CAPACITY_REACHED
    assert prio_err.context.requested_count == 26

    non_member_err = RotationV2ServiceError.priority_not_roster_member(non_member_user_ids=[1, 2])
    assert non_member_err.code is RotationV2ErrorCode.PRIORITY_NOT_ROSTER_MEMBER
    assert non_member_err.context.non_member_user_ids == (1, 2)

    assert RotationV2ServiceError.already_running().code is RotationV2ErrorCode.ALREADY_RUNNING
    assert RotationV2ServiceError.already_stopped().code is RotationV2ErrorCode.ALREADY_STOPPED
    assert RotationV2ServiceError.no_slots_configured().code is RotationV2ErrorCode.NO_SLOTS_CONFIGURED
    assert RotationV2ServiceError.last_slotted_team_running().code is RotationV2ErrorCode.LAST_SLOTTED_TEAM_RUNNING
    assert RotationV2ServiceError.last_slot_running().code is RotationV2ErrorCode.LAST_SLOT_RUNNING
    assert RotationV2ServiceError.invalid_block_transition(detail="bad").context.detail == "bad"
    assert [k.value for k in RotationLastSlotTargetKind] == ["team", "slot"]
