from datetime import UTC, datetime, timedelta

import pytest

from data.party.constants import PARTY_MAX_LEADERS, PARTY_MAX_MEMBERS, PartyKind
from data.rotation.constants import (
    MAX_ROTATION_TEAMS,
    MAX_SLOT_PRIORITIES,
    MAX_TEAM_SLOTS,
    ROTATION_SLOT_NAME_MAX_LENGTH,
    ROTATION_TEAM_NAME_MAX_LENGTH,
)
from services.errors import CommonErrorCode
from services.rotation.errors import RotationError, RotationErrorCode, RotationShiftDurationReason
from services.rotation.types import DisplacedShiftSummary, OverlapConflictContext, RotationPrerequisiteFailure


def test_rotation_error_constructors_and_context() -> None:
    guild_err = RotationError.guild_only()
    assert guild_err.code == CommonErrorCode.GUILD_ONLY

    assert RotationError.name_missing().code == RotationErrorCode.NAME_MISSING
    assert RotationError.name_too_long(max_length=50).context.limit == 50
    assert RotationError.alias_missing(max_length=8).context.limit == 8
    assert RotationError.alias_invalid_format(alias="bad!").context.alias == "bad!"
    assert RotationError.alias_reserved(alias="create").code == RotationErrorCode.ALIAS_RESERVED
    assert RotationError.description_too_long(max_length=50).context.limit == 50

    ch_err = RotationError.channel_already_bound(
        channel_id=555,
        conflict_alias="hene",
        conflict_party_kind="rotation",
    )
    assert ch_err.code == RotationErrorCode.CHANNEL_ALREADY_BOUND
    assert ch_err.context.channel_id == "555"
    assert ch_err.context.conflict_alias == "hene"
    assert ch_err.context.conflict_party_kind is PartyKind.ROTATION

    perm_err = RotationError.channel_missing_permissions(
        channel_id=555,
        missing_permissions=("view_channel", "send_messages", "view_channel"),
    )
    assert perm_err.context.missing_permissions == ("view_channel", "send_messages")

    unbound = RotationError.channel_not_bound(channel_id=555, action="join")
    assert unbound.code == RotationErrorCode.CHANNEL_NOT_BOUND
    assert unbound.context.channel_id == "555"
    assert unbound.context.action == "join"

    assert RotationError.channel_not_found(channel_id=555).code == RotationErrorCode.CHANNEL_NOT_FOUND
    assert RotationError.channel_locked(channel_id=555).code == RotationErrorCode.CHANNEL_LOCKED
    assert RotationError.channel_invalid_type(channel_id=555).code == RotationErrorCode.CHANNEL_INVALID_TYPE

    not_found = RotationError.not_found(alias="hene")
    assert not_found.code == RotationErrorCode.ROTATION_NOT_FOUND
    assert not_found.context.alias == "hene"

    assert RotationError.member_not_found(user_id=222).context.user_id == "222"
    assert RotationError.permission_denied(action="edit", alias="hene", is_leaderless=True).context.is_leaderless
    assert RotationError.private_join(alias="hene").code == RotationErrorCode.PRIVATE_JOIN
    assert RotationError.already_exists(alias="hene").code == RotationErrorCode.ALREADY_EXISTS
    assert RotationError.already_member(alias="hene", user_id=222).context.user_id == "222"

    cap = RotationError.capacity_reached(alias="hene", current_count=1000, requested_count=1)
    assert cap.context.limit == PARTY_MAX_MEMBERS

    lcap = RotationError.leader_capacity_reached(current_count=25, requested_count=1)
    assert lcap.context.limit == PARTY_MAX_LEADERS

    sys_user = type("SysUser", (), {"system": True, "bot": False})()
    bot_err = RotationError.bot_target(action="promote", user=sys_user)
    assert bot_err.context.is_system is True

    not_mem = RotationError.not_member(alias="hene", user_id=222, action="leave")
    assert not_mem.context.user_id == "222"

    target_err = RotationError.target_not_member(alias="hene", action="remove", user_ids=[222, "222", 333])
    assert target_err.context.user_ids == ("222", "333")

    prereq_err = RotationError.prerequisites_not_met(
        alias="hene",
        user_id=222,
        missing_prerequisites=[
            RotationPrerequisiteFailure.MISSING_TIMEZONE,
            RotationPrerequisiteFailure.MISSING_TIMEZONE,
            RotationPrerequisiteFailure.MISSING_CHARACTER,
        ],
    )
    assert prereq_err.code == RotationErrorCode.PREREQUISITES_NOT_MET
    assert prereq_err.context.missing_prerequisites == (
        RotationPrerequisiteFailure.MISSING_TIMEZONE,
        RotationPrerequisiteFailure.MISSING_CHARACTER,
    )


def test_rotation_error_value_error_guards() -> None:
    with pytest.raises(ValueError, match="Either alias or rotation_id"):
        RotationError.not_found()

    with pytest.raises(ValueError, match="at least one user ID"):
        RotationError.target_not_member(alias="hene", action="remove", user_ids=[])

    with pytest.raises(ValueError, match="at least one failure"):
        RotationError.prerequisites_not_met(alias="hene", user_id=222, missing_prerequisites=[])

    with pytest.raises(ValueError, match="at least one team name"):
        RotationError.slot_ambiguous(slot_name="Top", matching_team_names=[])

    with pytest.raises(ValueError, match="at least one user ID"):
        RotationError.priority_not_roster_member(user_ids=[])


def test_rotation_team_and_slot_error_constructors() -> None:
    assert RotationError.team_name_missing().code == RotationErrorCode.TEAM_NAME_MISSING
    assert RotationError.team_name_too_long().context.limit == ROTATION_TEAM_NAME_MAX_LENGTH
    assert RotationError.slot_name_missing().code == RotationErrorCode.SLOT_NAME_MISSING
    assert RotationError.slot_name_too_long().context.limit == ROTATION_SLOT_NAME_MAX_LENGTH

    team_nf = RotationError.team_not_found(team_name="ch19", alias="hene")
    assert team_nf.code == RotationErrorCode.TEAM_NOT_FOUND
    assert team_nf.context.team_name == "ch19"

    slot_nf = RotationError.slot_not_found(slot_name="Top", team_name="ch19", alias="hene")
    assert slot_nf.code == RotationErrorCode.SLOT_NOT_FOUND
    assert slot_nf.context.slot_name == "Top"
    assert slot_nf.context.team_name == "ch19"

    ambig = RotationError.slot_ambiguous(slot_name="Top", matching_team_names=["ch1", "ch1", "ch2"], alias="hene")
    assert ambig.code == RotationErrorCode.SLOT_AMBIGUOUS
    assert ambig.context.matching_team_names == ("ch1", "ch2")

    mismatch = RotationError.slot_team_mismatch(slot_name="Top", team_name="ch2")
    assert mismatch.code == RotationErrorCode.SLOT_TEAM_MISMATCH

    assert RotationError.no_teams_configured(alias="hene").code == RotationErrorCode.NO_TEAMS_CONFIGURED

    req_team = RotationError.team_required_multi_team(available_team_names=["ch1", "ch1", "ch2"], alias="hene")
    assert req_team.code == RotationErrorCode.TEAM_REQUIRED_MULTI_TEAM
    assert req_team.context.available_team_names == ("ch1", "ch2")

    assert RotationError.team_already_exists(team_name="ch19").code == RotationErrorCode.TEAM_ALREADY_EXISTS
    assert RotationError.team_capacity_reached(current_count=25).context.limit == MAX_ROTATION_TEAMS
    assert (
        RotationError.slot_already_exists(slot_name="Top", team_name="ch19").code
        == RotationErrorCode.SLOT_ALREADY_EXISTS
    )
    assert RotationError.slot_capacity_reached(team_name="ch19", current_count=25).context.limit == MAX_TEAM_SLOTS
    assert (
        RotationError.priority_capacity_reached(slot_name="Top", requested_count=26).context.limit
        == MAX_SLOT_PRIORITIES
    )
    assert RotationError.last_slotted_team_running(team_name="ch19").code == RotationErrorCode.LAST_SLOTTED_TEAM_RUNNING
    assert (
        RotationError.last_slot_running(slot_name="Top", team_name="ch19").code == RotationErrorCode.LAST_SLOT_RUNNING
    )

    prio_err = RotationError.priority_not_roster_member(
        user_ids=[222, "222", 333],
        slot_name="Top",
        team_name="ch19",
    )
    assert prio_err.code == RotationErrorCode.PRIORITY_NOT_ROSTER_MEMBER
    assert prio_err.context.user_ids == ("222", "333")

    already_running = RotationError.already_running(alias="hene")
    assert already_running.code == RotationErrorCode.ALREADY_RUNNING
    assert already_running.context.alias == "hene"
    assert RotationError.already_running().code == RotationErrorCode.ALREADY_RUNNING

    already_stopped = RotationError.already_stopped(alias="hene")
    assert already_stopped.code == RotationErrorCode.ALREADY_STOPPED
    assert already_stopped.context.alias == "hene"
    assert RotationError.already_stopped().code == RotationErrorCode.ALREADY_STOPPED

    no_slots = RotationError.no_slots_configured(alias="hene")
    assert no_slots.code == RotationErrorCode.NO_SLOTS_CONFIGURED
    assert no_slots.context.alias == "hene"
    assert RotationError.no_slots_configured().code == RotationErrorCode.NO_SLOTS_CONFIGURED


def test_rotation_override_error_constructors_and_dtos() -> None:
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)

    dur_err = RotationError.invalid_shift_duration(
        reason=RotationShiftDurationReason.INVALID_INCREMENT,
        raw_value="45m",
    )
    assert dur_err.code == RotationErrorCode.INVALID_SHIFT_DURATION
    assert dur_err.context.duration_reason is RotationShiftDurationReason.INVALID_INCREMENT
    assert dur_err.context.raw_value == "45m"

    stopped_err = RotationError.stopped_when_not_allowed(action="slot_assign", alias="hene")
    assert stopped_err.code == RotationErrorCode.STOPPED_WHEN_NOT_ALLOWED
    assert stopped_err.context.action == "slot_assign"

    horizon_err = RotationError.when_outside_horizon(
        target_utc=now + timedelta(hours=30),
        horizon_end_utc=now + timedelta(hours=24),
    )
    assert horizon_err.code == RotationErrorCode.WHEN_OUTSIDE_HORIZON
    assert horizon_err.context.horizon_end_utc == now + timedelta(hours=24)

    dup_seed = RotationError.slot_seed_duplicate_user(
        user_id=222,
        slot_name="Top",
        team_name="Team 1",
        alias="hene",
    )
    assert dup_seed.code == RotationErrorCode.SLOT_SEED_DUPLICATE_USER
    assert dup_seed.context.user_id == "222"
    assert dup_seed.context.slot_name == "Top"

    restricted = RotationError.target_restricted(user_id=222, alias="hene")
    assert restricted.code == RotationErrorCode.TARGET_RESTRICTED
    assert restricted.context.user_id == "222"

    prereqs = RotationError.target_prerequisites_not_met(
        user_id=222,
        missing_prerequisites=(
            RotationPrerequisiteFailure.MISSING_TIMEZONE,
            RotationPrerequisiteFailure.MISSING_TIMEZONE,
            RotationPrerequisiteFailure.MISSING_CHARACTER,
        ),
        alias="hene",
    )
    assert prereqs.code == RotationErrorCode.TARGET_PREREQUISITES_NOT_MET
    assert prereqs.context.missing_prerequisites == (
        RotationPrerequisiteFailure.MISSING_TIMEZONE,
        RotationPrerequisiteFailure.MISSING_CHARACTER,
    )
    with pytest.raises(ValueError, match="at least one failure"):
        RotationError.target_prerequisites_not_met(user_id=222, missing_prerequisites=[])

    off_sched = RotationError.assign_off_schedule_duration_required(
        user_id=222,
        slot_name="Top",
        target_utc=now,
    )
    assert off_sched.code == RotationErrorCode.ASSIGN_OFF_SCHEDULE_DURATION_REQUIRED
    assert off_sched.context.target_utc == now

    conflict = OverlapConflictContext(
        conflict_alias="hene",
        conflict_team_name="Team 1",
        conflict_slot_name="Bottom",
        conflict_start_utc=now,
        conflict_end_utc=now + timedelta(hours=2),
        is_same_rotation=True,
    )
    overlap_err = RotationError.shift_overlap_conflict(user_id=222, conflict=conflict)
    assert overlap_err.code == RotationErrorCode.SHIFT_OVERLAP_CONFLICT
    assert overlap_err.context.overlap_conflict == conflict

    overlap_fallback = RotationError.shift_overlap_conflict(user_id=222)
    assert overlap_fallback.code == RotationErrorCode.SHIFT_OVERLAP_CONFLICT
    assert overlap_fallback.context.user_id == "222"
    assert overlap_fallback.context.overlap_conflict is None

    with pytest.raises(ValueError, match="conflict_end_utc must be after conflict_start_utc"):
        OverlapConflictContext(
            conflict_alias="hene",
            conflict_team_name="Team 1",
            conflict_slot_name="Bottom",
            conflict_start_utc=now,
            conflict_end_utc=now,
            is_same_rotation=False,
        )

    summary = DisplacedShiftSummary(
        team_name="Team 1",
        slot_name="Bottom",
        user_id=333,
        start_utc=now,
        end_utc=now + timedelta(hours=1),
    )
    assert summary.user_id == 333
    with pytest.raises(ValueError, match="end_utc must be after start_utc"):
        DisplacedShiftSummary(
            team_name="Team 1",
            slot_name="Bottom",
            user_id=333,
            start_utc=now,
            end_utc=now,
        )

    already_open = RotationError.slot_already_open(slot_name="Top", team_name="Team 1", target_utc=now)
    assert already_open.code == RotationErrorCode.SLOT_ALREADY_OPEN

    assert RotationError.swap_requires_running(alias="hene").code == RotationErrorCode.SWAP_REQUIRES_RUNNING
    assert RotationError.swap_same_slot(slot_name="Top", team_name="Team 1").code == RotationErrorCode.SWAP_SAME_SLOT

    no_holder = RotationError.swap_no_active_holder(
        slot_a_name="Top",
        slot_b_name="Bottom",
        team_a_name="Team 1",
        team_b_name="Team 2",
    )
    assert no_holder.code == RotationErrorCode.SWAP_NO_ACTIVE_HOLDER
    assert no_holder.context.slot_names == ("Top", "Bottom")
    assert no_holder.context.team_names == ("Team 1", "Team 2")
    assert RotationError.swap_no_active_holder().context.slot_names == ()
    assert RotationError.swap_no_active_holder().context.team_names == ()
