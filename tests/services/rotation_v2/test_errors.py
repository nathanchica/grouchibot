"""Unit tests for `RotationV2ServiceError` codes, contexts, and constructors."""

from uuid import uuid4

from services.errors import ServiceError
from services.rotation_v2.eligibility import RotationEligibilityFailure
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


def test_step1_service_error_constructors_and_codes():
    rot_id = uuid4()
    team_id = uuid4()
    slot_id = uuid4()

    not_found = RotationV2ServiceError.rotation_not_found(rotation_id=rot_id, alias="main")
    assert not_found.code is RotationV2ErrorCode.ROTATION_NOT_FOUND
    assert not_found.context.rotation_id == rot_id
    assert not_found.context.alias == "main"

    unbound = RotationV2ServiceError.channel_not_bound(channel_id=200, action="view")
    assert unbound.code is RotationV2ErrorCode.CHANNEL_NOT_BOUND
    assert unbound.context.channel_id == 200
    assert unbound.context.action == "view"

    denied = RotationV2ServiceError.permission_denied(
        action="create",
        alias="main",
        is_leaderless=True,
        requires_admin=True,
    )
    assert denied.code is RotationV2ErrorCode.PERMISSION_DENIED
    assert denied.context.is_leaderless is True
    assert denied.context.requires_admin is True

    assert RotationV2ServiceError.alias_already_exists(alias="main").code is RotationV2ErrorCode.ALIAS_ALREADY_EXISTS
    bound = RotationV2ServiceError.channel_already_bound(channel_id=200, conflict_alias="other")
    assert bound.code is RotationV2ErrorCode.CHANNEL_ALREADY_BOUND
    assert bound.context.conflict_alias == "other"
    assert RotationV2ServiceError.role_already_assigned(role_id=300).context.role_id == 300

    assert RotationV2ServiceError.invalid_name(max_limit=50).code is RotationV2ErrorCode.INVALID_NAME
    assert RotationV2ServiceError.invalid_alias(alias="bad!", max_limit=8).code is RotationV2ErrorCode.INVALID_ALIAS
    assert RotationV2ServiceError.invalid_description(max_limit=200).code is RotationV2ErrorCode.INVALID_DESCRIPTION
    assert RotationV2ServiceError.invalid_team_name(max_limit=50).code is RotationV2ErrorCode.INVALID_TEAM_NAME
    assert RotationV2ServiceError.invalid_slot_name(max_limit=30).code is RotationV2ErrorCode.INVALID_SLOT_NAME

    assert RotationV2ServiceError.team_not_found(team_id=team_id, team_name="ch19", alias="main").context.team_id == (
        team_id
    )
    assert (
        RotationV2ServiceError.team_already_exists(team_name="ch19", alias="main").code
        is RotationV2ErrorCode.TEAM_ALREADY_EXISTS
    )
    assert RotationV2ServiceError.no_teams_configured(alias="main").code is RotationV2ErrorCode.NO_TEAMS_CONFIGURED
    req_team = RotationV2ServiceError.team_required_multi_team(available_team_names=["ch19", "ch20"], alias="main")
    assert req_team.code is RotationV2ErrorCode.TEAM_REQUIRED_MULTI_TEAM
    assert req_team.context.available_team_names == ("ch19", "ch20")

    assert RotationV2ServiceError.slot_not_found(slot_id=slot_id, slot_name="Top").context.slot_id == slot_id
    assert RotationV2ServiceError.slot_already_exists(slot_name="Top").code is RotationV2ErrorCode.SLOT_ALREADY_EXISTS
    ambig = RotationV2ServiceError.slot_ambiguous(slot_name="Top", matching_team_names=["ch19", "ch20"])
    assert ambig.code is RotationV2ErrorCode.SLOT_AMBIGUOUS
    assert ambig.context.matching_team_names == ("ch19", "ch20")

    not_roster = RotationV2ServiceError.user_not_in_roster(user_id=5, alias="main", action="slot_assign")
    assert not_roster.code is RotationV2ErrorCode.USER_NOT_IN_ROSTER
    assert not_roster.context.user_id == 5

    inelig = RotationV2ServiceError.member_ineligible(
        user_id=5,
        eligibility_failures=(RotationEligibilityFailure.MISSING_TIMEZONE,),
    )
    assert inelig.code is RotationV2ErrorCode.MEMBER_INELIGIBLE
    assert inelig.context.eligibility_failures == (RotationEligibilityFailure.MISSING_TIMEZONE,)

    conflict = RotationV2ServiceError.seed_conflict(user_id=5, slot_id=slot_id, slot_name="Top", team_name="ch19")
    assert conflict.code is RotationV2ErrorCode.SEED_CONFLICT
    assert conflict.context.slot_id == slot_id

    stopped = RotationV2ServiceError.seed_requires_stopped(alias="main", action="slot_assign")
    assert stopped.code is RotationV2ErrorCode.SEED_REQUIRES_STOPPED

    already_member = RotationV2ServiceError.already_in_roster(user_id=5, alias="main")
    assert already_member.code is RotationV2ErrorCode.ALREADY_IN_ROSTER
    assert already_member.context.user_id == 5
    assert already_member.context.alias == "main"

    private_join = RotationV2ServiceError.private_rotation_join(alias="main")
    assert private_join.code is RotationV2ErrorCode.PRIVATE_ROTATION_JOIN
    assert private_join.context.alias == "main"

    assert RotationV2ServiceError.already_running(alias="main").context.alias == "main"
    assert RotationV2ServiceError.already_stopped(alias="main").context.alias == "main"
    assert RotationV2ServiceError.no_slots_configured(alias="main").context.alias == "main"
