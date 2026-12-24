"""Unit tests for `RotationV2ServiceError` codes, contexts, and constructors."""

from datetime import UTC, datetime
from uuid import uuid4

from data.rotation_v2.constants import RotationCheckinStatus, RotationFillStatus
from services.errors import ServiceError
from services.rotation_v2.eligibility import RotationEligibilityFailure
from services.rotation_v2.errors import (
    RotationDurationErrorReason,
    RotationLastSlotTargetKind,
    RotationV2ErrorCode,
    RotationV2ServiceError,
)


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


def test_interactive_shift_service_error_constructors_and_codes():
    rot_id = uuid4()
    slot_id = uuid4()
    checkin_id = uuid4()
    fill_id = uuid4()
    start = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)
    end = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)

    not_running = RotationV2ServiceError.rotation_not_running(alias="main", action="cover")
    assert not_running.code is RotationV2ErrorCode.ROTATION_NOT_RUNNING
    assert not_running.context.alias == "main"
    assert not_running.context.action == "cover"

    bad_duration = RotationV2ServiceError.invalid_duration(
        reason=RotationDurationErrorReason.INVALID_UNTIL,
        raw_value="until now",
        max_hours=18,
    )
    assert bad_duration.code is RotationV2ErrorCode.INVALID_DURATION
    assert bad_duration.context.duration_reason is RotationDurationErrorReason.INVALID_UNTIL
    assert bad_duration.context.raw_value == "until now"
    assert bad_duration.context.max_hours == 18

    assert RotationV2ServiceError.checkin_not_found(checkin_id=checkin_id).context.checkin_id == checkin_id
    resolved = RotationV2ServiceError.checkin_already_resolved(
        checkin_id=checkin_id,
        checkin_status=RotationCheckinStatus.CONFIRMED,
    )
    assert resolved.code is RotationV2ErrorCode.CHECKIN_ALREADY_RESOLVED
    assert resolved.context.checkin_status is RotationCheckinStatus.CONFIRMED
    wrong_user = RotationV2ServiceError.checkin_not_assigned_user(checkin_id=checkin_id, user_id=42)
    assert wrong_user.code is RotationV2ErrorCode.CHECKIN_NOT_ASSIGNED_USER
    assert wrong_user.context.user_id == 42

    assert RotationV2ServiceError.no_scheduled_blocks(alias="main", user_id=42).code is (
        RotationV2ErrorCode.NO_SCHEDULED_BLOCKS
    )
    assert RotationV2ServiceError.not_in_active_shift(alias="main", user_id=42).code is (
        RotationV2ErrorCode.NOT_IN_ACTIVE_SHIFT
    )
    not_assigned = RotationV2ServiceError.cover_blocks_not_assigned(
        alias="main",
        user_id=42,
        start_utc=start,
        end_utc=end,
    )
    assert not_assigned.code is RotationV2ErrorCode.COVER_BLOCKS_NOT_ASSIGNED
    assert not_assigned.context.start_utc == start
    assert not_assigned.context.end_utc == end

    already_cover = RotationV2ServiceError.cover_already_active(
        alias="main",
        slot_id=slot_id,
        slot_name="Top",
        team_name="Team 1",
        fill_request_id=fill_id,
    )
    assert already_cover.code is RotationV2ErrorCode.COVER_ALREADY_ACTIVE
    assert already_cover.context.fill_request_id == fill_id

    assert RotationV2ServiceError.fill_request_not_found(fill_request_id=fill_id).context.fill_request_id == fill_id
    closed_fill = RotationV2ServiceError.fill_request_already_closed(
        fill_request_id=fill_id,
        fill_status=RotationFillStatus.FILLED,
    )
    assert closed_fill.code is RotationV2ErrorCode.FILL_REQUEST_ALREADY_CLOSED
    assert closed_fill.context.fill_status is RotationFillStatus.FILLED
    assert RotationV2ServiceError.fill_request_not_holder_backed(fill_request_id=fill_id).code is (
        RotationV2ErrorCode.FILL_REQUEST_NOT_HOLDER_BACKED
    )
    assert RotationV2ServiceError.fill_not_holder(fill_request_id=fill_id, user_id=42).code is (
        RotationV2ErrorCode.FILL_NOT_HOLDER
    )

    assert RotationV2ServiceError.claim_gap_unavailable(
        alias="main", slot_id=slot_id, fill_request_id=fill_id
    ).code is (RotationV2ErrorCode.CLAIM_GAP_UNAVAILABLE)
    assert RotationV2ServiceError.claim_window_not_imminent(alias="main", start_utc=start).code is (
        RotationV2ErrorCode.CLAIM_WINDOW_NOT_IMMINENT
    )
    assert RotationV2ServiceError.claim_already_holder(alias="main", user_id=42).code is (
        RotationV2ErrorCode.CLAIM_ALREADY_HOLDER
    )
    exceeds = RotationV2ServiceError.claim_exceeds_gap(
        alias="main",
        block_count=4,
        max_blocks=2,
        start_utc=start,
        end_utc=end,
    )
    assert exceeds.code is RotationV2ErrorCode.CLAIM_EXCEEDS_GAP
    assert exceeds.context.block_count == 4
    assert exceeds.context.max_blocks == 2

    conflict = RotationV2ServiceError.claim_user_conflict(
        user_id=42,
        start_utc=start,
        conflict_rotation_id=rot_id,
        conflict_alias="other",
        alias="main",
    )
    assert conflict.code is RotationV2ErrorCode.CLAIM_USER_CONFLICT
    assert conflict.context.conflict_rotation_id == rot_id
    assert conflict.context.conflict_alias == "other"


def test_override_service_error_constructors_and_codes():
    rot_id = uuid4()
    slot_id = uuid4()
    second_slot_id = uuid4()
    start = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)
    end = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)

    outside = RotationV2ServiceError.when_outside_horizon(alias="main", start_utc=start, end_utc=end)
    assert outside.code is RotationV2ErrorCode.WHEN_OUTSIDE_HORIZON
    assert outside.context.start_utc == start
    assert outside.context.end_utc == end

    assign_conflict = RotationV2ServiceError.assign_user_conflict(
        user_id=42,
        start_utc=start,
        conflict_rotation_id=rot_id,
        conflict_alias="other",
        conflict_slot_id=slot_id,
        conflict_slot_name="Top",
        conflict_team_name="ch19",
        alias="main",
    )
    assert assign_conflict.code is RotationV2ErrorCode.ASSIGN_USER_CONFLICT
    assert assign_conflict.context.conflict_slot_id == slot_id
    assert assign_conflict.context.conflict_slot_name == "Top"
    assert assign_conflict.context.conflict_team_name == "ch19"

    already_open = RotationV2ServiceError.slot_already_open(
        alias="main",
        team_name="ch19",
        slot_id=slot_id,
        slot_name="Top",
        start_utc=start,
        end_utc=end,
    )
    assert already_open.code is RotationV2ErrorCode.SLOT_ALREADY_OPEN
    assert already_open.context.slot_name == "Top"

    same_slot = RotationV2ServiceError.swap_same_slot(
        alias="main",
        team_name="ch19",
        slot_id=slot_id,
        slot_name="Top",
    )
    assert same_slot.code is RotationV2ErrorCode.SWAP_SAME_SLOT
    assert same_slot.context.slot_id == slot_id

    no_holder = RotationV2ServiceError.swap_no_active_holder(
        alias="main",
        slot_id=slot_id,
        slot_name="Top",
        team_name="ch19",
        second_slot_id=second_slot_id,
        second_slot_name="Bottom",
        second_team_name="ch20",
    )
    assert no_holder.code is RotationV2ErrorCode.SWAP_NO_ACTIVE_HOLDER
    assert no_holder.context.second_slot_id == second_slot_id
    assert no_holder.context.second_slot_name == "Bottom"
    assert no_holder.context.second_team_name == "ch20"
