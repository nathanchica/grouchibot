from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from data.classicrank.types import ClassicRankCharacter
from data.party.constants import PartyAccess, PartyKind
from data.rotation.constants import (
    MAX_SLOT_PRIORITIES,
    RotationCheckinStatus,
    RotationStatus,
)
from data.rotation.models import RotationSlot
from data.rotation.types import (
    RotationListEntry,
    RotationListPage,
    RotationMembersPage,
    RotationSlotSummary,
    RotationSummary,
    RotationTeamSummary,
    VacatedRotationShift,
)
from services.errors import CommonErrorCode
from services.party.errors import PartyError
from services.party.types import PartyRoleWarningCode
from services.rotation.errors import (
    RotationError,
    RotationErrorCode,
    RotationErrorContext,
    RotationShiftDurationReason,
)
from services.rotation.types import (
    AddRotationMembersOutcome,
    CreateRotationSlotOutcome,
    CreateRotationTeamOutcome,
    DeleteRotationSlotOutcome,
    DeleteRotationTeamOutcome,
    DemoteRotationLeadersOutcome,
    EditRotationResult,
    IneligibleRotationMember,
    InitialSlotAssignment,
    JoinRotationResult,
    LeaveRotationResult,
    OverlapConflictContext,
    PromoteRotationLeadersOutcome,
    RemoveRotationMemberOutcome,
    RenameRotationSlotOutcome,
    RenameRotationTeamOutcome,
    RotationPrerequisiteFailure,
    RotationRosterMemberEntry,
    SkippedSeedWarning,
    StartRotationOutcome,
    StopRotationOutcome,
    UpdateRotationChannelResult,
    UpdateSlotPrioritiesOutcome,
)
from tests.factories import make_party_member, make_rotation, make_rotation_team
from utils.constants import GUILD_ONLY_ERROR
from views.rotation.formatting.cards import (
    build_rotation_info_sections,
    build_rotation_team_inspector_sections,
    format_bounded_discord_text,
    format_rotation_info_channel,
    format_rotation_info_header,
    format_rotation_info_leaders,
    format_rotation_info_teams,
    format_rotation_list_body,
    format_rotation_members_roster,
    format_rotation_roster_entry,
    format_rotation_slot_state,
    format_rotation_team_inspector,
    format_rotation_team_status_summary,
)
from views.rotation.formatting.common import (
    LEADERLESS_ROTATION_NOTICE,
    MAX_LAYOUT_VIEW_TEXT_CHARS,
    ROTATION_BECAME_LEADERLESS_NOTICE,
    ROTATION_NO_LONGER_EXISTS_ERROR,
    format_bounded_bullet_section,
    format_rotation_access_label,
    format_rotation_card_heading,
    format_rotation_slot_duration,
    format_rotation_slot_label,
    format_rotation_status_label,
    pluralize,
)
from views.rotation.formatting.errors import (
    format_rotation_error_message,
    format_rotation_missing_permissions,
    format_rotation_prerequisite_failure,
    format_rotation_role_warnings,
    format_rotation_validation_errors,
)
from views.rotation.formatting.lifecycle import (
    build_rotation_started_sections,
    format_rotation_started_assignments,
    format_rotation_started_header,
    format_rotation_stopped_card,
)
from views.rotation.formatting.notices import (
    build_rotation_notice_embed,
    format_rotation_channel_updated_message,
    format_rotation_created_message,
    format_rotation_deleted_message,
    format_rotation_display_update_failed_message,
    format_rotation_edited_message,
    format_rotation_joined_message,
    format_rotation_leaders_demoted_message,
    format_rotation_leaders_promoted_message,
    format_rotation_left_message,
    format_rotation_member_removed_message,
    format_rotation_members_added_message,
    format_rotation_skipped_seed_warnings,
    format_rotation_slot_added_message,
    format_rotation_slot_deleted_message,
    format_rotation_slot_priorities_updated_message,
    format_rotation_slot_renamed_message,
    format_rotation_team_added_message,
    format_rotation_team_deleted_message,
    format_rotation_team_renamed_message,
)


def _assert_no_em_dash(text: str) -> None:
    assert "—" not in text


def test_format_rotation_error_message_covers_all_codes_and_guards() -> None:
    cases: list[tuple[RotationError, tuple[str, ...]]] = [
        (RotationError.guild_only(), (GUILD_ONLY_ERROR,)),
        (RotationError.name_missing(), ("Rotation name cannot be empty",)),
        (RotationError.name_too_long(max_length=50), ("50 characters or fewer",)),
        (RotationError.alias_missing(max_length=8), ("1-8 characters",)),
        (RotationError.alias_invalid_format(alias="bad alias", max_length=8), ("bad alias", "1-8 characters")),
        (RotationError.alias_reserved(alias="create"), ("create", "reserved keyword")),
        (RotationError.description_too_long(max_length=50), ("50 characters or fewer",)),
        (RotationError.channel_invalid_type(channel_id=999), ("text channels, public threads, and private threads",)),
        (RotationError.channel_not_found(channel_id=999), ("<#999>", "could not be found")),
        (RotationError.channel_locked(channel_id=999), ("<#999>", "locked")),
        (
            RotationError.channel_missing_permissions(
                channel_id=999,
                missing_permissions=("view_channel", "send_messages_in_threads"),
            ),
            ("<#999>", "View Channel", "Send Messages in Threads"),
        ),
        (RotationError.channel_missing_permissions(channel_id=999), ("<#999>", "missing required permissions")),
        (
            RotationError.channel_already_bound(
                channel_id=999,
                conflict_alias="hene",
                conflict_party_kind=PartyKind.ROTATION,
            ),
            ("<#999>", "rotation `hene`", "/rotation channel"),
        ),
        (
            RotationError.channel_already_bound(
                channel_id=999,
                conflict_alias="kpq",
                conflict_party_kind=PartyKind.STANDARD,
            ),
            ("<#999>", "standard party `kpq`"),
        ),
        (
            RotationError.channel_already_bound(channel_id=999),
            ("<#999>", "already bound"),
        ),
        (RotationError.channel_not_bound(channel_id=999, action="join"), ("not bound to a rotation", "/rotation list")),
        (RotationError.not_found(alias="hene"), ("Could not find a rotation", "`hene`")),
        (RotationError.not_found(rotation_id=str(uuid4())), (ROTATION_NO_LONGER_EXISTS_ERROR,)),
        (RotationError.member_not_found(user_id=222), ("<@222>",)),
        (
            RotationError.permission_denied(action="edit", alias="hene", is_leaderless=False),
            ("Only a rotation leader or a server admin", "edit `hene`"),
        ),
        (
            RotationError.permission_denied(action="member_add", alias="hene", is_leaderless=True),
            ("no leaders", "only a server admin", "add roster members to it"),
        ),
        (
            RotationError.permission_denied(action="team_add", alias="hene", is_leaderless=False),
            ("add teams to `hene`",),
        ),
        (
            RotationError.permission_denied(action="team_rename", alias="hene", is_leaderless=False),
            ("rename teams in `hene`",),
        ),
        (
            RotationError.permission_denied(action="team_delete", alias="hene", is_leaderless=False),
            ("delete teams from `hene`",),
        ),
        (
            RotationError.permission_denied(action="slot_add", alias="hene", is_leaderless=False),
            ("add slots to `hene`",),
        ),
        (
            RotationError.permission_denied(action="slot_rename", alias="hene", is_leaderless=False),
            ("rename slots in `hene`",),
        ),
        (
            RotationError.permission_denied(action="slot_delete", alias="hene", is_leaderless=False),
            ("delete slots from `hene`",),
        ),
        (
            RotationError.permission_denied(action="slot_priority", alias="hene", is_leaderless=False),
            ("manage slot priorities in `hene`",),
        ),
        (
            RotationError.permission_denied(action="start", alias="hene", is_leaderless=False),
            ("start `hene`",),
        ),
        (
            RotationError.permission_denied(action="stop", alias="hene", is_leaderless=False),
            ("stop `hene`",),
        ),
        (RotationError.private_join(alias="hene"), ("`hene` is private",)),
        (RotationError.already_exists(alias="hene"), ("`hene` already exists",)),
        (RotationError.already_member(alias="hene", user_id=222), ("already on the roster", "`hene`")),
        (RotationError.capacity_reached(alias="hene", max_members=1000), ("`hene`", "1000 roster members")),
        (RotationError.leader_capacity_reached(max_leaders=25), ("25 leaders",)),
        (RotationError.bot_target(action="promote", is_system=False), ("a bot",)),
        (RotationError.bot_target(action="promote", is_system=True), ("a system account",)),
        (RotationError.not_member(alias="hene", user_id=222, action="leave"), ("not on the roster of `hene`",)),
        (
            RotationError.target_not_member(alias="hene", action="member_remove", user_ids=(222, 333)),
            ("<@222>", "<@333>", "are not on the roster of `hene`"),
        ),
        (
            RotationError.prerequisites_not_met(
                alias="hene",
                user_id=222,
                missing_prerequisites=(
                    RotationPrerequisiteFailure.MISSING_TIMEZONE,
                    RotationPrerequisiteFailure.MISSING_CHARACTER,
                    RotationPrerequisiteFailure.AVAILABILITY_PAUSED,
                    RotationPrerequisiteFailure.MISSING_AVAILABILITY,
                ),
            ),
            (
                "`hene`",
                "/settings timezone",
                "/characters add",
                "/availability",
                "Unpause your availability in `/availability`.",
                "Configure active hours in `/availability`.",
            ),
        ),
        (RotationError.team_name_missing(), ("Team name cannot be empty",)),
        (RotationError.team_name_too_long(max_length=50), ("Team name must be 50 characters or fewer",)),
        (RotationError.slot_name_missing(), ("Slot name cannot be empty",)),
        (RotationError.slot_name_too_long(max_length=30), ("Slot name must be 30 characters or fewer",)),
        (RotationError.team_not_found(team_name="ch19"), ("Could not find team", "ch19")),
        (RotationError.slot_not_found(slot_name="Top", team_name="ch19"), ("Top", "ch19")),
        (
            RotationError.slot_ambiguous(slot_name="Top", matching_team_names=("ch1", "ch2")),
            ("Top", "ch1", "ch2", "autocomplete", "<team>:<slot>"),
        ),
        (RotationError.slot_team_mismatch(slot_name="Top", team_name="ch2"), ("Top", "does not belong to team", "ch2")),
        (RotationError.no_teams_configured(), ("/rotation team add",)),
        (
            RotationError.team_required_multi_team(available_team_names=("ch1", "ch2")),
            ("multiple teams", "ch1", "ch2", "autocomplete"),
        ),
        (RotationError.team_already_exists(team_name="ch19"), ("ch19", "already exists")),
        (RotationError.team_capacity_reached(max_teams=25), ("25 teams",)),
        (RotationError.slot_already_exists(slot_name="Top", team_name="ch19"), ("Top", "ch19", "already exists")),
        (RotationError.slot_capacity_reached(team_name="ch19", max_slots=25), ("ch19", "25 slots")),
        (RotationError.priority_capacity_reached(slot_name="Top", max_priorities=25), ("Top", "25 priority members")),
        (RotationError.last_slotted_team_running(), ("last team with slots", "/rotation stop")),
        (RotationError.last_slot_running(), ("last slot", "/rotation stop")),
        (
            RotationError.priority_not_roster_member(user_ids=(222, 333)),
            ("<@222>", "<@333>", "/rotation member add"),
        ),
        (RotationError.already_running(alias="hene"), ("`hene`", "already running")),
        (RotationError.already_running(), ("already running",)),
        (RotationError.already_stopped(alias="hene"), ("`hene`", "already stopped")),
        (RotationError.already_stopped(), ("already stopped",)),
        (RotationError.no_slots_configured(alias="hene"), ("`hene`", "no slots configured", "/rotation slot add")),
        (RotationError.no_slots_configured(), ("no slots configured", "/rotation slot add")),
        (
            RotationError.permission_denied(action="slot_assign", alias="hene"),
            ("assign slots in `hene`",),
        ),
        (
            RotationError.permission_denied(action="slot_unassign", alias="hene"),
            ("unassign slots in `hene`",),
        ),
        (
            RotationError.permission_denied(action="slot_swap", alias="hene"),
            ("swap slots in `hene`",),
        ),
        (
            RotationError.invalid_shift_duration(reason=RotationShiftDurationReason.MISSING),
            ("Please provide a shift duration", "30m"),
        ),
        (
            RotationError.invalid_shift_duration(reason=RotationShiftDurationReason.MISSING_UNIT, raw_value="2"),
            ("`2`", "missing a time unit"),
        ),
        (
            RotationError.invalid_shift_duration(reason=RotationShiftDurationReason.UNPARSEABLE, raw_value="abc"),
            ("`abc`", "Could not understand"),
        ),
        (
            RotationError.invalid_shift_duration(reason=RotationShiftDurationReason.NON_POSITIVE),
            ("greater than 0",),
        ),
        (
            RotationError.invalid_shift_duration(reason=RotationShiftDurationReason.TOO_SHORT),
            ("at least **30m**",),
        ),
        (
            RotationError.invalid_shift_duration(reason=RotationShiftDurationReason.TOO_LONG),
            ("cannot exceed **18h**",),
        ),
        (
            RotationError.invalid_shift_duration(reason=RotationShiftDurationReason.INVALID_INCREMENT, raw_value="45m"),
            ("`45m`", "multiple of **30m**"),
        ),
        (
            RotationError.stopped_when_not_allowed(action="slot_assign", alias="hene"),
            ("stopped", "/rotation start"),
        ),
        (
            RotationError.stopped_when_not_allowed(action="slot_unassign", alias="hene"),
            ("stopped", "unassign slots immediately"),
        ),
        (
            RotationError.when_outside_horizon(
                target_utc=datetime(2026, 12, 17, 12, 0, tzinfo=UTC),
                horizon_end_utc=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
            ),
            ("outside the current schedule horizon", "<t:"),
        ),
        (
            RotationError.slot_seed_duplicate_user(user_id=222, slot_name="Top", team_name="Team 1"),
            ("<@222>", "Top", "Team 1", "/rotation slot unassign"),
        ),
        (
            RotationError.target_restricted(user_id=222),
            ("<@222>", "restricted"),
        ),
        (
            RotationError.target_prerequisites_not_met(
                user_id=222,
                missing_prerequisites=(
                    RotationPrerequisiteFailure.MISSING_TIMEZONE,
                    RotationPrerequisiteFailure.MISSING_CHARACTER,
                ),
            ),
            ("<@222>", "/settings timezone", "/characters add"),
        ),
        (
            RotationError.assign_off_schedule_duration_required(user_id=222, slot_name="Top"),
            ("<@222>", "no active availability", "duration"),
        ),
        (
            RotationError.shift_overlap_conflict(
                user_id=222,
                conflict=OverlapConflictContext(
                    conflict_alias="hene",
                    conflict_team_name="Team 1",
                    conflict_slot_name="Bottom",
                    conflict_start_utc=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
                    conflict_end_utc=datetime(2026, 12, 16, 14, 0, tzinfo=UTC),
                    is_same_rotation=True,
                ),
            ),
            ("<@222>", "`hene`", "Team 1 / Bottom", "<t:", "/rotation slot swap"),
        ),
        (
            RotationError.slot_already_open(
                slot_name="Top",
                team_name="Team 1",
                target_utc=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
            ),
            ("Top", "Team 1", "OPEN", "<t:"),
        ),
        (
            RotationError.swap_requires_running(alias="hene"),
            ("`hene`", "stopped", "/rotation start"),
        ),
        (
            RotationError.swap_same_slot(slot_name="Top"),
            ("Top", "with itself"),
        ),
        (
            RotationError.swap_no_active_holder(slot_a_name="Top", slot_b_name="Bottom"),
            ("Top", "Bottom", "active shift holder"),
        ),
    ]

    for err, expected_substrings in cases:
        formatted = format_rotation_error_message(error=err)
        _assert_no_em_dash(formatted)
        assert "seed" not in formatted.lower()
        for sub in expected_substrings:
            assert sub in formatted

    # Every RotationErrorCode member must be covered above.
    covered_codes = {err.code for err, _ in cases}
    assert set(RotationErrorCode).issubset(covered_codes)

    with pytest.raises(TypeError, match="Unsupported rotation error"):
        format_rotation_error_message(error=PartyError.guild_only())  # type: ignore[arg-type]

    bad_guild_only = RotationError(code=CommonErrorCode.GUILD_ONLY, context="bad")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="Unsupported rotation error"):
        format_rotation_error_message(error=bad_guild_only)

    bad_code = RotationError(code="unknown_code", context="bad")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="Unsupported rotation error"):
        format_rotation_error_message(error=bad_code)


def test_format_rotation_overlap_conflict_same_vs_cross_rotation() -> None:
    start = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    end = start + timedelta(hours=2)

    same_rot = format_rotation_error_message(
        error=RotationError.shift_overlap_conflict(
            user_id=222,
            conflict=OverlapConflictContext(
                conflict_alias="hene",
                conflict_team_name="Team 1",
                conflict_slot_name="Bottom",
                conflict_start_utc=start,
                conflict_end_utc=end,
                is_same_rotation=True,
            ),
        )
    )
    _assert_no_em_dash(same_rot)
    assert "/rotation slot swap" in same_rot
    assert "`hene`" in same_rot
    assert "Team 1 / Bottom" in same_rot

    cross_rot = format_rotation_error_message(
        error=RotationError.shift_overlap_conflict(
            user_id=222,
            conflict=OverlapConflictContext(
                conflict_alias="leafre",
                conflict_team_name="Main",
                conflict_slot_name="Top",
                conflict_start_utc=start,
                conflict_end_utc=end,
                is_same_rotation=False,
            ),
        )
    )
    _assert_no_em_dash(cross_rot)
    assert "/rotation slot swap" not in cross_rot
    assert "`leafre`" in cross_rot
    assert "Main / Top" in cross_rot

    fallback_overlap = format_rotation_error_message(error=RotationError.shift_overlap_conflict(user_id=222))
    _assert_no_em_dash(fallback_overlap)
    assert fallback_overlap == "<@222> already holds an overlapping shift at that time."

    multi_same = format_rotation_error_message(error=RotationError.swap_same_slot(slot_name="Top", team_name="CH1"))
    _assert_no_em_dash(multi_same)
    assert "**Top** in team **CH1**" in multi_same

    multi_no_holder = format_rotation_error_message(
        error=RotationError.swap_no_active_holder(
            slot_a_name="Top",
            slot_b_name="Top",
            team_a_name="CH1",
            team_b_name="CH2",
        )
    )
    _assert_no_em_dash(multi_no_holder)
    assert "**[CH1] Top**" in multi_no_holder
    assert "**[CH2] Top**" in multi_no_holder

    for fallback_err in (
        RotationError(code=RotationErrorCode.SHIFT_OVERLAP_CONFLICT, context=RotationErrorContext(user_ids=("222",))),
        RotationError.when_outside_horizon(),
        RotationError.slot_already_open(slot_name="Top"),
        RotationError.swap_no_active_holder(),
    ):
        fallback_msg = format_rotation_error_message(error=fallback_err)
        assert fallback_msg
        _assert_no_em_dash(fallback_msg)


def test_format_rotation_validation_errors_and_prerequisites() -> None:
    single = format_rotation_validation_errors(errors=(RotationError.name_missing(),))
    assert single == "Rotation name cannot be empty."

    multi = format_rotation_validation_errors(
        errors=(RotationError.name_missing(), RotationError.alias_reserved(alias="list"))
    )
    assert "Please fix the following issues:" in multi
    assert "Rotation name cannot be empty." in multi
    assert "`list` is a reserved keyword" in multi
    _assert_no_em_dash(multi)

    with pytest.raises(ValueError, match="at least one"):
        format_rotation_validation_errors(errors=())

    for failure in RotationPrerequisiteFailure:
        self_msg = format_rotation_prerequisite_failure(failure=failure, for_self=True)
        other_msg = format_rotation_prerequisite_failure(failure=failure, for_self=False)
        assert self_msg
        assert other_msg
        _assert_no_em_dash(self_msg)
        _assert_no_em_dash(other_msg)

    assert format_rotation_missing_permissions(permissions=("view_channel", "custom_perm")) == (
        "View Channel and Custom Perm"
    )


def test_format_rotation_role_warnings_and_labels() -> None:
    assert format_rotation_role_warnings(warnings=()) is None

    all_codes: tuple[PartyRoleWarningCode, ...] = (
        "role_create_missing_permissions",
        "role_create_failed",
        "divider_role_missing",
        "divider_role_above_bot",
        "role_position_failed",
        "role_assign_missing_permissions",
        "role_assign_failed",
        "role_unassign_missing_permissions",
        "role_unassign_failed",
        "expired_role_unassign_missing_permissions",
        "expired_role_unassign_failed",
        "role_rename_missing_permissions",
        "role_rename_failed",
        "role_delete_missing_permissions",
        "role_delete_failed",
        "role_missing",
    )
    formatted = format_rotation_role_warnings(warnings=(*all_codes, "role_missing"))
    assert formatted is not None
    lines = formatted.splitlines()
    assert len(lines) == len(all_codes)
    _assert_no_em_dash(formatted)

    assert format_rotation_status_label(status=RotationStatus.RUNNING) == "Running"
    assert format_rotation_status_label(status=RotationStatus.STOPPED) == "Stopped"
    assert format_rotation_access_label(access=PartyAccess.PUBLIC) == "Public"
    assert format_rotation_access_label(access=PartyAccess.PRIVATE) == "Invite-only"


def test_format_rotation_card_roster_and_list_sections() -> None:
    rot_id = uuid4()
    team_1 = RotationTeamSummary(team_id=uuid4(), name="Team 1", sort_order=1, slot_count=1)
    team_2 = RotationTeamSummary(team_id=uuid4(), name="ch19", sort_order=2, slot_count=3)
    summary = RotationSummary(
        rotation_id=rot_id,
        server_id=1,
        name="Henesys Map",
        alias="hene",
        access=PartyAccess.PRIVATE,
        description="24/7 grind",
        role_id=888,
        channel_id=555,
        status=RotationStatus.RUNNING,
        horizon_end_utc=None,
        sticky_message_id=None,
        started_at=None,
        leader_ids=(100,),
        member_count=1,
        teams=(team_1, team_2),
    )

    guild_with_role = SimpleNamespace(get_role=MagicMock(return_value=object()))
    header = format_rotation_info_header(summary=summary, guild=guild_with_role)  # type: ignore[arg-type]
    assert "## [hene] Henesys Map `Running`" in header
    assert "<@&888>" in header
    assert "<#555>" not in header
    assert "1 member" in header
    assert "*(Invite-only)*" in header
    assert "24/7 grind" in header
    _assert_no_em_dash(header)

    assert format_rotation_info_channel(channel_id=555) == "### Channel\n<#555>"
    assert format_rotation_info_channel(channel_id=None) is None

    guild_missing_role = SimpleNamespace(get_role=MagicMock(return_value=None))
    header_no_role = format_rotation_info_header(summary=summary, guild=guild_missing_role)  # type: ignore[arg-type]
    assert "<@&888>" not in header_no_role
    header_known_role = format_rotation_info_header(
        summary=summary,
        guild=guild_missing_role,  # type: ignore[arg-type]
        known_role_id=888,
    )
    assert "<@&888>" in header_known_role

    assert LEADERLESS_ROTATION_NOTICE in format_rotation_info_leaders(leader_ids=())
    leaders_text = format_rotation_info_leaders(leader_ids=(100,), display_names={"100": "Alice"})
    assert "[Alice](https://discord.com/users/100)" in leaders_text

    empty_teams_summary = RotationSummary(
        rotation_id=rot_id,
        server_id=1,
        name="Henesys Map",
        alias="hene",
        access=PartyAccess.PUBLIC,
        description=None,
        role_id=None,
        channel_id=555,
        status=RotationStatus.STOPPED,
        horizon_end_utc=None,
        sticky_message_id=None,
        started_at=None,
        leader_ids=(100,),
        member_count=1,
        teams=(),
    )
    assert "*No teams configured yet.*" in format_rotation_info_teams(summary=empty_teams_summary)
    teams_text = format_rotation_info_teams(summary=summary)
    assert "**Team 1** (1 slot)" in teams_text
    assert "**ch19** (3 slots)" in teams_text

    empty_page = RotationMembersPage(members=(), page=0, page_size=15, total_count=0, total_pages=1)
    assert "*No roster members in this rotation.*" in format_rotation_members_roster(page=empty_page, entries=())

    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    entries = (
        RotationRosterMemberEntry(
            member=make_party_member(party_id=rot_id, user_id=100, joined_at=now),
            display_name="Alice",
            is_leader=True,
            character_name="HeroMain",
            character_level=145,
            classicrank_character=ClassicRankCharacter(
                world="windia",
                name="HeroMain",
                display_name="HeroMain",
                level=145,
                job="Hero",
                fame=10,
                profile_url="https://classicrank.com/chars/HeroMain",
            ),
        ),
        RotationRosterMemberEntry(
            member=make_party_member(party_id=rot_id, user_id=200, joined_at=now),
            display_name="Bob",
            is_leader=False,
            character_name="UnscannedChar",
            character_level=None,
        ),
        RotationRosterMemberEntry(
            member=make_party_member(party_id=rot_id, user_id=300, joined_at=now),
            display_name="Cara",
            is_leader=False,
            character_name=None,
            character_level=None,
        ),
    )
    roster_page = RotationMembersPage(
        members=tuple(entry.member for entry in entries),
        page=0,
        page_size=15,
        total_count=3,
        total_pages=1,
    )
    roster_text = format_rotation_members_roster(page=roster_page, entries=entries)
    assert "`\u00a01` **HeroMain** • Hero Lv. 145\n`\u00a0\u00a0` <@100> (Leader)" in roster_text
    assert "`\u00a02` **UnscannedChar**\n`\u00a0\u00a0` <@200>" in roster_text
    assert "`\u00a03` *No character registered*\n`\u00a0\u00a0` <@300>" in roster_text
    assert (
        format_rotation_roster_entry(entry=entries[0])
        == "`\u00a01` **HeroMain** • Hero Lv. 145\n`\u00a0\u00a0` <@100> (Leader)"
    )
    assert (
        format_rotation_roster_entry(entry=entries[0], index=16)
        == "`16` **HeroMain** • Hero Lv. 145\n`\u00a0\u00a0` <@100> (Leader)"
    )
    roster_page_2 = RotationMembersPage(
        members=tuple(entry.member for entry in entries),
        page=1,
        page_size=15,
        total_count=18,
        total_pages=2,
    )
    roster_text_page_2 = format_rotation_members_roster(page=roster_page_2, entries=entries)
    assert "`16` **HeroMain** • Hero Lv. 145\n`\u00a0\u00a0` <@100> (Leader)" in roster_text_page_2
    assert "`17` **UnscannedChar**\n`\u00a0\u00a0` <@200>" in roster_text_page_2
    assert "`18` *No character registered*\n`\u00a0\u00a0` <@300>" in roster_text_page_2
    _assert_no_em_dash(roster_text)

    empty_list = RotationListPage(entries=(), page=0, page_size=25, total_count=0, total_pages=1)
    assert format_rotation_list_body(list_page=empty_list) == "No rotations have been created in this server yet."

    list_page = RotationListPage(
        entries=(
            RotationListEntry(
                rotation_id=rot_id,
                server_id=1,
                name="Henesys Map",
                alias="hene",
                access=PartyAccess.PRIVATE,
                channel_id=555,
                status=RotationStatus.STOPPED,
                team_count=1,
                slot_count=2,
                member_count=5,
                leader_ids=(100,),
            ),
        ),
        page=0,
        page_size=25,
        total_count=1,
        total_pages=1,
    )
    list_body = format_rotation_list_body(list_page=list_page)
    assert "[hene] **Henesys Map** *(Invite-only)* `Stopped` • <#555> • 1 team • 5 members" in list_body
    _assert_no_em_dash(list_body)


def test_format_rotation_reply_messages() -> None:
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    rot = make_rotation(
        name="Henesys",
        alias="hene",
        channel_id=555,
        teams=(make_rotation_team(name="Team 1"),),
    )
    prev_rot = make_rotation(id=rot.id, name="Old", alias="old", channel_id=444)

    created = format_rotation_created_message(rotation=rot, role_warnings=("role_create_failed",))
    assert "Created rotation **Henesys** (`hene`)." in created
    assert "Could not create a Discord role for this rotation" in created

    failed_disp = format_rotation_display_update_failed_message(confirmation="Done.", changed=True)
    assert "display could not be updated" in failed_disp

    edited = format_rotation_edited_message(result=EditRotationResult(previous=prev_rot, rotation=rot))
    assert "Updated rotation **Henesys** (`hene`) (renamed from `old`): Public." in edited

    chan_same = format_rotation_channel_updated_message(
        result=UpdateRotationChannelResult(rotation=rot, previous_channel_id=555, changed=False)
    )
    assert "already bound to <#555>" in chan_same

    chan_moved = format_rotation_channel_updated_message(
        result=UpdateRotationChannelResult(rotation=rot, previous_channel_id=444, changed=True)
    )
    assert "from <#444> to <#555>" in chan_moved

    deleted = format_rotation_deleted_message(rotation=rot)
    assert "Rotation **Henesys** (`hene`) was deleted." in deleted

    joined = format_rotation_joined_message(
        result=JoinRotationResult(
            rotation=rot,
            member=make_party_member(party_id=rot.id, user_id=200, joined_at=now),
            active_character_name="BishopMain",
        )
    )
    assert "Joined rotation **Henesys** (`hene`) with active character **BishopMain**." in joined

    vacated_shift = VacatedRotationShift(
        shift_id=uuid4(),
        slot_id=uuid4(),
        user_id=200,
        original_start_utc=now,
        original_end_utc=datetime(2026, 12, 15, 14, 0, tzinfo=UTC),
        vacated_start_utc=now,
        vacated_end_utc=datetime(2026, 12, 15, 14, 0, tzinfo=UTC),
        was_active=True,
        checkin_status="confirmed",  # type: ignore[arg-type]
    )
    left = format_rotation_left_message(result=LeaveRotationResult(rotation=rot, vacated_shifts=(vacated_shift,)))
    assert "You left rotation **Henesys** (`hene`)." in left
    assert "Vacated 1 scheduled shift." in left

    added_mix = format_rotation_members_added_message(
        outcome=AddRotationMembersOutcome(
            rotation=rot,
            added_user_ids=(200,),
            already_member_user_ids=(201,),
            ineligible_members=(
                IneligibleRotationMember(
                    user_id=202,
                    missing_prerequisites=(
                        RotationPrerequisiteFailure.MISSING_TIMEZONE,
                        RotationPrerequisiteFailure.MISSING_CHARACTER,
                    ),
                ),
            ),
            active_character_names={200: "Hero200"},
        )
    )
    assert "<@200> (**Hero200**)" in added_mix
    assert "Already on roster: <@201>." in added_mix
    assert (
        "<@202>: missing timezone (`/settings timezone`) and no registered character (`/characters add`)" in added_mix
    )

    added_already_only = format_rotation_members_added_message(
        outcome=AddRotationMembersOutcome(
            rotation=rot,
            added_user_ids=(),
            already_member_user_ids=(201,),
        )
    )
    assert "<@201> is already on the roster" in added_already_only

    removed = format_rotation_member_removed_message(
        outcome=RemoveRotationMemberOutcome(
            rotation=rot,
            removed_user_id=200,
            self_removed=False,
            vacated_shifts=(vacated_shift, vacated_shift),
        )
    )
    assert "Removed <@200> from **Henesys** (`hene`)." in removed
    assert "Vacated 2 scheduled shifts." in removed

    promoted = format_rotation_leaders_promoted_message(
        outcome=PromoteRotationLeadersOutcome(rotation=rot, promoted_user_ids=(200,), skipped_leader_ids=(100,))
    )
    assert "Promoted <@200> to leader" in promoted
    assert "Already leader(s): <@100>." in promoted

    promoted_none = format_rotation_leaders_promoted_message(
        outcome=PromoteRotationLeadersOutcome(rotation=rot, promoted_user_ids=(), skipped_leader_ids=(100,))
    )
    assert "<@100> is already rotation leader(s)" in promoted_none

    demoted = format_rotation_leaders_demoted_message(
        outcome=DemoteRotationLeadersOutcome(
            rotation=rot,
            demoted_user_ids=(100,),
            skipped_non_leader_ids=(200,),
            became_leaderless=True,
        )
    )
    assert "Demoted <@100> from leader" in demoted
    assert "Not leader(s): <@200>." in demoted
    assert ROTATION_BECAME_LEADERLESS_NOTICE in demoted

    demoted_none = format_rotation_leaders_demoted_message(
        outcome=DemoteRotationLeadersOutcome(rotation=rot, demoted_user_ids=(), skipped_non_leader_ids=(200,))
    )
    assert "<@200> is not currently rotation leader(s)" in demoted_none

    embed = build_rotation_notice_embed(description="Hello", title="Title")
    assert embed.title == "Title"
    assert embed.description == "Hello"

    for text in (
        created,
        failed_disp,
        edited,
        chan_same,
        chan_moved,
        deleted,
        joined,
        left,
        added_mix,
        added_already_only,
        removed,
        promoted,
        promoted_none,
        demoted,
        demoted_none,
    ):
        _assert_no_em_dash(text)


def test_format_rotation_team_and_slot_confirmation_messages() -> None:
    rot = make_rotation(name="Henesys", alias="hene")
    team = make_rotation_team(rotation_id=rot.id, name="ch19")
    slot = RotationSlot(id=uuid4(), rotation_id=rot.id, team_id=team.id, name="Top", sort_order=1)

    team_added = format_rotation_team_added_message(outcome=CreateRotationTeamOutcome(rotation=rot, team=team))
    assert team_added == "Added team **ch19** to **Henesys** (`hene`)."

    team_renamed = format_rotation_team_renamed_message(
        outcome=RenameRotationTeamOutcome(rotation=rot, team=team, previous_name="ch18", changed=True)
    )
    assert "Renamed team **ch18** to **ch19**" in team_renamed

    team_unchanged = format_rotation_team_renamed_message(
        outcome=RenameRotationTeamOutcome(rotation=rot, team=team, previous_name="ch19", changed=False)
    )
    assert "already has that name" in team_unchanged

    team_deleted = format_rotation_team_deleted_message(
        outcome=DeleteRotationTeamOutcome(rotation=rot, deleted_team=team, deleted_slot_count=2)
    )
    assert "Removed team **ch19** (2 slots)" in team_deleted

    slot_added = format_rotation_slot_added_message(
        outcome=CreateRotationSlotOutcome(rotation=rot, team=team, slot=slot)
    )
    assert "Added slot **Top** to team **ch19**" in slot_added

    slot_renamed = format_rotation_slot_renamed_message(
        outcome=RenameRotationSlotOutcome(rotation=rot, team=team, slot=slot, previous_name="Left", changed=True)
    )
    assert slot_renamed == "Renamed slot **Left** to **Top** in team **ch19**."

    slot_unchanged = format_rotation_slot_renamed_message(
        outcome=RenameRotationSlotOutcome(rotation=rot, team=team, slot=slot, previous_name="Top", changed=False)
    )
    assert "already has that name" in slot_unchanged

    slot_deleted = format_rotation_slot_deleted_message(
        outcome=DeleteRotationSlotOutcome(rotation=rot, team=team, deleted_slot=slot, deleted_priority_count=1)
    )
    assert "Removed slot **Top** from team **ch19**" in slot_deleted

    prio_updated = format_rotation_slot_priorities_updated_message(
        outcome=UpdateSlotPrioritiesOutcome(
            rotation=rot,
            team=team,
            slot=slot,
            priority_user_ids=(100, 200),
            previous_priority_user_ids=(),
        )
    )
    assert f"(2/{MAX_SLOT_PRIORITIES})" in prio_updated
    assert "<@100> and <@200>" in prio_updated

    prio_cleared = format_rotation_slot_priorities_updated_message(
        outcome=UpdateSlotPrioritiesOutcome(
            rotation=rot,
            team=team,
            slot=slot,
            priority_user_ids=(),
            previous_priority_user_ids=(100,),
        )
    )
    assert prio_cleared == "Cleared priority members for slot **Top** in team **ch19**."

    for text in (
        team_added,
        team_renamed,
        team_unchanged,
        team_deleted,
        slot_added,
        slot_renamed,
        slot_unchanged,
        slot_deleted,
        prio_updated,
        prio_cleared,
    ):
        _assert_no_em_dash(text)


def test_format_rotation_slot_state_inline_compact_and_inspector_sections() -> None:
    rot_id = uuid4()
    team_1_id = uuid4()
    team_2_id = uuid4()

    assert format_rotation_slot_duration(seconds=7200) == "2h"
    assert format_rotation_slot_duration(seconds=5400) == "1h 30m"
    assert format_rotation_slot_duration(seconds=1800) == "30m"
    assert format_rotation_slot_duration(seconds=45) == "45s"
    with pytest.raises(ValueError, match="positive integer"):
        format_rotation_slot_duration(seconds=0)

    open_slot = RotationSlotSummary(slot_id=uuid4(), team_id=team_1_id, name="Left", sort_order=1, priority_count=2)
    seeded_slot = RotationSlotSummary(
        slot_id=uuid4(),
        team_id=team_1_id,
        name="Top",
        sort_order=2,
        seeded_user_id=100,
        seeded_duration_seconds=5400,
        priority_count=1,
    )
    active_cover_slot = RotationSlotSummary(
        slot_id=uuid4(),
        team_id=team_1_id,
        name="Bottom",
        sort_order=3,
        active_user_id=200,
        active_checkin_status=RotationCheckinStatus.SEEKING_FILL,
        priority_count=3,
    )
    names = {"100": "Alice", "200": "Bob"}

    assert format_rotation_slot_state(slot=open_slot, status=RotationStatus.STOPPED) == "OPEN • 2 priority"
    assert (
        format_rotation_slot_state(slot=seeded_slot, status=RotationStatus.STOPPED, display_names=names)
        == "Assigned: [Alice](https://discord.com/users/100) (1h 30m) • 1 priority"
    )
    assert (
        format_rotation_slot_state(slot=active_cover_slot, status=RotationStatus.RUNNING, display_names=names)
        == "[Bob](https://discord.com/users/200) [Needs Cover] • 3 priority"
    )
    active_ok_slot = RotationSlotSummary(
        slot_id=uuid4(),
        team_id=team_1_id,
        name="Mid",
        sort_order=4,
        active_user_id=100,
        active_checkin_status=RotationCheckinStatus.CONFIRMED,
        priority_count=0,
    )
    assert (
        format_rotation_slot_state(slot=active_ok_slot, status=RotationStatus.RUNNING, display_names=names)
        == "[Alice](https://discord.com/users/100)"
    )

    team_1 = RotationTeamSummary(
        team_id=team_1_id,
        name="ch19",
        sort_order=1,
        slot_count=3,
        slots=(active_cover_slot, open_slot, seeded_slot),
        seeded_slot_count=1,
        active_slot_count=1,
    )
    team_2 = RotationTeamSummary(team_id=team_2_id, name="ch20", sort_order=2, slot_count=0)
    inline_summary = RotationSummary(
        rotation_id=rot_id,
        server_id=1,
        name="Henesys Map",
        alias="hene",
        access=PartyAccess.PUBLIC,
        description=None,
        role_id=None,
        channel_id=555,
        status=RotationStatus.STOPPED,
        horizon_end_utc=None,
        sticky_message_id=None,
        started_at=None,
        leader_ids=(100,),
        member_count=2,
        teams=(team_2, team_1),
    )
    inline_text = format_rotation_info_teams(summary=inline_summary, display_names=names)
    assert inline_text.index("**ch19** (3 slots)") < inline_text.index("**ch20** (0 slots)")
    assert inline_text.index("**Left** - OPEN • 2 priority") < inline_text.index("**Top** - Assigned:")
    assert "*No slots configured yet.*" in inline_text
    _assert_no_em_dash(inline_text)

    # Compact mode (> 25 total slots) renders summary bullets for both stopped and running rotations.
    large_team_1 = RotationTeamSummary(
        team_id=team_1_id,
        name="ch19",
        sort_order=1,
        slot_count=20,
        seeded_slot_count=4,
        active_slot_count=12,
    )
    large_team_2 = RotationTeamSummary(
        team_id=team_2_id,
        name="ch20",
        sort_order=2,
        slot_count=10,
        seeded_slot_count=0,
        active_slot_count=8,
    )
    compact_stopped = RotationSummary(
        rotation_id=rot_id,
        server_id=1,
        name="Henesys Map",
        alias="hene",
        access=PartyAccess.PUBLIC,
        description=None,
        role_id=None,
        channel_id=555,
        status=RotationStatus.STOPPED,
        horizon_end_utc=None,
        sticky_message_id=None,
        started_at=None,
        leader_ids=(100,),
        member_count=2,
        teams=(large_team_1, large_team_2),
    )
    stopped_text = format_rotation_info_teams(summary=compact_stopped)
    assert "• **ch19** - 20 slots, 4 assigned" in stopped_text
    assert "• **ch20** - 10 slots" in stopped_text
    assert "Select a team below" in stopped_text
    _assert_no_em_dash(stopped_text)

    assert format_rotation_team_status_summary(team=large_team_1, status=RotationStatus.RUNNING) == "12/20 active"
    assert (
        format_rotation_team_status_summary(team=large_team_1, status=RotationStatus.STOPPED) == "20 slots, 4 assigned"
    )
    assert format_rotation_team_status_summary(team=large_team_2, status=RotationStatus.STOPPED) == "10 slots"
    single_slot_team = RotationTeamSummary(
        team_id=uuid4(),
        name="solo",
        sort_order=3,
        slot_count=1,
        active_slot_count=0,
        seeded_slot_count=0,
        slots=(),
    )
    assert format_rotation_team_status_summary(team=single_slot_team, status=RotationStatus.STOPPED) == "1 slot"

    compact_running = RotationSummary(
        rotation_id=rot_id,
        server_id=1,
        name="Henesys Map",
        alias="hene",
        access=PartyAccess.PUBLIC,
        description=None,
        role_id=None,
        channel_id=555,
        status=RotationStatus.RUNNING,
        horizon_end_utc=None,
        sticky_message_id=None,
        started_at=None,
        leader_ids=(100,),
        member_count=2,
        teams=(large_team_1, large_team_2),
    )
    running_text = format_rotation_info_teams(summary=compact_running)
    assert "• **ch19** - 12/20 active" in running_text
    assert "• **ch20** - 8/10 active" in running_text
    _assert_no_em_dash(running_text)

    inspector_empty = format_rotation_team_inspector(team=team_2, slots=(), status=RotationStatus.STOPPED)
    assert "### ch20 (0 slots)" in inspector_empty
    assert "*No slots configured yet.*" in inspector_empty

    inspector_full = format_rotation_team_inspector(
        team=team_1,
        slots=(active_cover_slot, open_slot, seeded_slot),
        status=RotationStatus.RUNNING,
        display_names=names,
    )
    assert "### ch19 (3 slots)" in inspector_full
    assert "[Bob](https://discord.com/users/200) [Needs Cover] • 3 priority" in inspector_full
    _assert_no_em_dash(inspector_full)

    # Bounded post-escaped helper preserves normal text and bounds markdown-heavy strings.
    assert format_bounded_discord_text(text="Team Alpha", max_length=50) == "Team Alpha"
    bounded = format_bounded_discord_text(text="*" * 50, max_length=50)
    assert len(bounded) <= 50
    assert bounded.endswith("…")

    # Section builders stay strictly under 4,000 chars even with adversarial markdown escaping.
    leader_ids = tuple(100_000_000_000_000_000 + idx for idx in range(25))
    adv_names = {str(uid): "*" * 30 for uid in leader_ids}
    adv_teams = tuple(
        RotationTeamSummary(
            team_id=uuid4(),
            name="*" * 50,
            sort_order=idx + 1,
            slot_count=1,
            slots=(
                RotationSlotSummary(
                    slot_id=uuid4(),
                    team_id=uuid4(),
                    name="*" * 30,
                    sort_order=1,
                    seeded_user_id=leader_ids[0],
                    seeded_duration_seconds=5400,
                    priority_count=25,
                ),
            ),
            seeded_slot_count=1,
        )
        for idx in range(25)
    )
    adv_summary = RotationSummary(
        rotation_id=rot_id,
        server_id=1,
        name="*" * 50,
        alias="_" * 8,
        access=PartyAccess.PRIVATE,
        description="*" * 50,
        role_id=999_999_999_999_999_999,
        channel_id=999_999_999_999_999_999,
        status=RotationStatus.STOPPED,
        horizon_end_utc=None,
        sticky_message_id=None,
        started_at=None,
        leader_ids=leader_ids,
        member_count=1000,
        teams=adv_teams,
    )
    header, channel, leaders, teams = build_rotation_info_sections(summary=adv_summary, display_names=adv_names)
    total = sum(len(part) for part in (header, channel, leaders, teams) if part is not None)
    assert total < MAX_LAYOUT_VIEW_TEXT_CHARS

    inspector_slots = tuple(
        RotationSlotSummary(
            slot_id=uuid4(),
            team_id=adv_teams[0].team_id,
            name="[" * 30,
            sort_order=idx + 1,
            active_user_id=leader_ids[0],
            active_checkin_status=RotationCheckinStatus.SEEKING_FILL,
            priority_count=25,
        )
        for idx in range(25)
    )
    insp_header, insp_team = build_rotation_team_inspector_sections(
        summary=adv_summary,
        team=adv_teams[0],
        slots=inspector_slots,
        display_names=adv_names,
    )
    assert len(insp_header) + len(insp_team) < MAX_LAYOUT_VIEW_TEXT_CHARS


def test_format_rotation_start_stop_and_skipped_seed_warnings() -> None:
    assert pluralize(count=0, singular="shift") == "shifts"
    assert pluralize(count=1, singular="shift") == "shift"
    assert pluralize(count=2, singular="shift") == "shifts"
    assert pluralize(count=2, singular="person", plural="people") == "people"

    started_at = datetime(2026, 12, 16, 14, 12, tzinfo=UTC)
    horizon_end = datetime(2026, 12, 17, 14, 30, tzinfo=UTC)
    rot = make_rotation(name="Henesys *Map*", alias="hene_1", status=RotationStatus.RUNNING)

    header = format_rotation_started_header(
        rotation=rot,
        started_at=started_at,
        horizon_end_utc=horizon_end,
    )
    assert "## Rotation Started - [hene\\_1] Henesys \\*Map\\* `Running`" in header
    assert f"<t:{int(started_at.timestamp())}:t>" in header
    assert f"<t:{int(started_at.timestamp())}:R>" in header
    assert f"<t:{int(horizon_end.timestamp())}:f>" in header
    _assert_no_em_dash(header)

    t1_id = uuid4()
    t2_id = uuid4()
    s1_end = datetime(2026, 12, 16, 18, 0, tzinfo=UTC)
    s2_start = datetime(2026, 12, 16, 14, 20, tzinfo=UTC)
    s2_end = datetime(2026, 12, 16, 16, 0, tzinfo=UTC)

    inline_outcome = StartRotationOutcome(
        rotation=rot,
        started_at=started_at,
        horizon_end_utc=horizon_end,
        initial_assignments=(
            InitialSlotAssignment(
                team_id=t2_id,
                team_name="ch20",
                team_sort_order=2,
                slot_id=uuid4(),
                slot_name="OpenSlot",
                slot_sort_order=1,
            ),
            InitialSlotAssignment(
                team_id=t1_id,
                team_name="ch19",
                team_sort_order=1,
                slot_id=uuid4(),
                slot_name="Imminent",
                slot_sort_order=2,
                user_id=202,
                start_utc=s2_start,
                end_utc=s2_end,
                is_imminent=True,
            ),
            InitialSlotAssignment(
                team_id=t1_id,
                team_name="ch19",
                team_sort_order=1,
                slot_id=uuid4(),
                slot_name="Main",
                slot_sort_order=1,
                user_id=101,
                start_utc=started_at,
                end_utc=s1_end,
                is_imminent=False,
                was_seeded=True,
            ),
        ),
        mention_user_ids=(101, 202),
    )
    inline_text = format_rotation_started_assignments(outcome=inline_outcome)
    assert inline_text.index("**ch19**") < inline_text.index("**ch20**")
    assert inline_text.index("**Main**") < inline_text.index("**Imminent**")
    assert f"<@101> (until <t:{int(s1_end.timestamp())}:t>) (assigned)" in inline_text
    assert f"<@202> (starts <t:{int(s2_start.timestamp())}:R>, until <t:{int(s2_end.timestamp())}:t>)" in inline_text
    assert "**OpenSlot** - OPEN" in inline_text
    _assert_no_em_dash(inline_text)

    # Empty assignments fallback.
    empty_outcome = StartRotationOutcome(
        rotation=rot,
        started_at=started_at,
        horizon_end_utc=horizon_end,
        initial_assignments=(),
        mention_user_ids=(),
    )
    assert "*No slots configured.*" in format_rotation_started_assignments(outcome=empty_outcome)

    # Compact mode (> 25 slots) with active, imminent, and all-open variants.
    compact_assignments = tuple(
        InitialSlotAssignment(
            team_id=t1_id if idx < 20 else t2_id,
            team_name="ch19" if idx < 20 else "ch20",
            team_sort_order=1 if idx < 20 else 2,
            slot_id=uuid4(),
            slot_name=f"Slot {idx}",
            slot_sort_order=idx,
            user_id=100 + idx if idx < 2 else None,
            start_utc=started_at if idx == 0 else (s2_start if idx == 1 else None),
            end_utc=s1_end if idx < 2 else None,
            is_imminent=(idx == 1),
        )
        for idx in range(26)
    )
    compact_outcome = StartRotationOutcome(
        rotation=rot,
        started_at=started_at,
        horizon_end_utc=horizon_end,
        initial_assignments=compact_assignments,
        mention_user_ids=(100, 101, 100),
    )
    compact_text = format_rotation_started_assignments(outcome=compact_outcome)
    assert "• **ch19** - 1/20 active (1 starting soon)" in compact_text
    assert "• **ch20** - 0/6 active" in compact_text
    assert "**Initial Holders:** <@100>, <@101>" in compact_text
    _assert_no_em_dash(compact_text)

    compact_all_open = StartRotationOutcome(
        rotation=rot,
        started_at=started_at,
        horizon_end_utc=horizon_end,
        initial_assignments=tuple(
            InitialSlotAssignment(
                team_id=t1_id,
                team_name="ch19",
                team_sort_order=1,
                slot_id=uuid4(),
                slot_name=f"Slot {idx}",
                slot_sort_order=idx,
            )
            for idx in range(26)
        ),
        mention_user_ids=(),
    )
    all_open_text = format_rotation_started_assignments(outcome=compact_all_open)
    assert "No initial holders assigned (all slots OPEN)." in all_open_text

    # Tiny mention budgets cleanly omit the holders line without mid-sentence truncation.
    tiny_open = format_rotation_started_assignments(outcome=compact_all_open, max_mentions_chars=10)
    assert "-# ..." not in tiny_open
    assert "…" not in tiny_open
    assert "No initial holders" not in tiny_open

    tiny_populated = format_rotation_started_assignments(outcome=compact_outcome, max_mentions_chars=10)
    assert "-# ..." not in tiny_populated
    assert "…" not in tiny_populated
    assert "**Initial Holders:**" not in tiny_populated

    # Skipped seed warnings formatting and bounding.
    assert format_rotation_skipped_seed_warnings(warnings=()) is None
    assert (
        format_rotation_skipped_seed_warnings(
            warnings=(SkippedSeedWarning(team_name="T", slot_name="S", user_id=1, reason="not_member"),),
            max_chars=0,
        )
        is None
    )

    warnings = (
        SkippedSeedWarning(team_name="ch19", slot_name="Top", user_id=11, reason="not_member"),
        SkippedSeedWarning(team_name="ch19", slot_name="Mid", user_id=22, reason="departed"),
        SkippedSeedWarning(team_name="ch19", slot_name="Bot", user_id=33, reason="restricted"),
        SkippedSeedWarning(
            team_name="ch20",
            slot_name="Left",
            user_id=44,
            reason="prerequisites_not_met",
            missing_prerequisites=(
                RotationPrerequisiteFailure.MISSING_TIMEZONE,
                RotationPrerequisiteFailure.MISSING_CHARACTER,
                RotationPrerequisiteFailure.AVAILABILITY_PAUSED,
                RotationPrerequisiteFailure.MISSING_AVAILABILITY,
            ),
        ),
        SkippedSeedWarning(team_name="ch20", slot_name="Right", user_id=55, reason="already_booked"),
    )
    full_warnings = format_rotation_skipped_seed_warnings(warnings=warnings, max_chars=None)
    assert full_warnings is not None
    assert "### Skipped Assignments" in full_warnings
    assert "<@11> skipped (not on the roster)" in full_warnings
    assert "<@22> skipped (left server)" in full_warnings
    assert "<@33> skipped (restricted)" in full_warnings
    assert (
        "<@44> skipped (missing prerequisites: missing timezone, no registered character, "
        "availability paused, and no active availability)" in full_warnings
    )
    assert "<@55> skipped (already booked on another shift)" in full_warnings
    _assert_no_em_dash(full_warnings)

    bounded_warnings = format_rotation_skipped_seed_warnings(warnings=warnings, max_chars=180)
    assert bounded_warnings is not None
    assert len(bounded_warnings) <= 180
    assert "more skipped assignment" in bounded_warnings
    _assert_no_em_dash(bounded_warnings)

    compact_warnings = format_rotation_skipped_seed_warnings(warnings=warnings, max_chars=75)
    assert compact_warnings == "### Skipped Assignments\n-# 5 skipped assignments omitted due to length."

    short_tail_warnings = format_rotation_skipped_seed_warnings(warnings=warnings, max_chars=35)
    assert short_tail_warnings == "-# (+5 skipped assignments)"

    assert format_rotation_skipped_seed_warnings(warnings=warnings, max_chars=10) is None

    # Stop card formatting (singular vs plural and optional lines).
    stopped_singular = format_rotation_stopped_card(
        outcome=StopRotationOutcome(
            rotation=make_rotation(name="Henesys", alias="hene", status=RotationStatus.STOPPED),
            stopped_at=started_at,
            truncated_shift_count=1,
            deleted_future_shift_count=1,
            cancelled_fill_request_count=1,
            deleted_opt_out_count=1,
        )
    )
    assert "## Rotation Stopped - [hene] Henesys `Stopped`" in stopped_singular
    assert "Ended **1** active shift and cleared **1** upcoming shift." in stopped_singular
    assert "Cancelled **1** active fill request." in stopped_singular
    assert "Cleared **1** scheduled opt-out." in stopped_singular
    assert "Roster members, teams, slots, and priority lists were preserved." in stopped_singular
    _assert_no_em_dash(stopped_singular)

    stopped_zero = format_rotation_stopped_card(
        outcome=StopRotationOutcome(
            rotation=make_rotation(name="Henesys", alias="hene", status=RotationStatus.STOPPED),
            stopped_at=started_at,
            truncated_shift_count=0,
            deleted_future_shift_count=4,
            cancelled_fill_request_count=0,
            deleted_opt_out_count=0,
        )
    )
    assert "Ended **0** active shifts and cleared **4** upcoming shifts." in stopped_zero
    assert "Cancelled" not in stopped_zero
    assert "opt-out" not in stopped_zero
    _assert_no_em_dash(stopped_zero)

    # build_rotation_started_sections keeps total length < 4,000 even under adversarial inputs.
    sections = build_rotation_started_sections(outcome=inline_outcome)
    assert len(sections.header_text) + len(sections.assignments_text) < MAX_LAYOUT_VIEW_TEXT_CHARS
    assert sections.warnings_text is None
    assert sections.mention_user_ids == (101, 202)


def test_format_rotation_seeded_slot_preview_with_and_without_duration() -> None:
    rot_id = uuid4()
    team_id = uuid4()
    names = {"100": "Alice", "200": "Bob"}

    seeded_with_duration = RotationSlotSummary(
        slot_id=uuid4(),
        team_id=team_id,
        name="Main",
        sort_order=1,
        seeded_user_id=100,
        seeded_duration_seconds=7200,
        priority_count=0,
    )
    seeded_without_duration = RotationSlotSummary(
        slot_id=uuid4(),
        team_id=team_id,
        name="Support",
        sort_order=2,
        seeded_user_id=200,
        seeded_duration_seconds=None,
        priority_count=0,
    )
    seeded_without_duration_and_priority = RotationSlotSummary(
        slot_id=uuid4(),
        team_id=team_id,
        name="Flex",
        sort_order=3,
        seeded_user_id=200,
        seeded_duration_seconds=None,
        priority_count=2,
    )
    unseeded_slot = RotationSlotSummary(
        slot_id=uuid4(),
        team_id=team_id,
        name="Bench",
        sort_order=4,
    )

    assert (
        format_rotation_slot_state(
            slot=seeded_with_duration,
            status=RotationStatus.STOPPED,
            display_names=names,
        )
        == "Assigned: [Alice](https://discord.com/users/100) (2h)"
    )
    assert (
        format_rotation_slot_state(
            slot=seeded_without_duration,
            status=RotationStatus.STOPPED,
            display_names=names,
        )
        == "Assigned: [Bob](https://discord.com/users/200)"
    )
    assert (
        format_rotation_slot_state(
            slot=seeded_without_duration_and_priority,
            status=RotationStatus.STOPPED,
            display_names=names,
        )
        == "Assigned: [Bob](https://discord.com/users/200) • 2 priority"
    )
    assert (
        format_rotation_slot_state(
            slot=seeded_with_duration,
            status=RotationStatus.STOPPED,
            display_names=names,
            link_user=False,
        )
        == "Assigned: Alice (2h)"
    )
    assert (
        format_rotation_slot_state(
            slot=seeded_without_duration,
            status=RotationStatus.STOPPED,
            display_names=names,
            link_user=False,
        )
        == "Assigned: Bob"
    )
    assert format_rotation_slot_state(slot=unseeded_slot, status=RotationStatus.STOPPED) == "OPEN"

    team = RotationTeamSummary(
        team_id=team_id,
        name="ch19",
        sort_order=1,
        slot_count=4,
        slots=(seeded_with_duration, seeded_without_duration, seeded_without_duration_and_priority, unseeded_slot),
        seeded_slot_count=3,
    )
    stopped_summary = RotationSummary(
        rotation_id=rot_id,
        server_id=1,
        name="Henesys Map",
        alias="hene",
        access=PartyAccess.PUBLIC,
        description=None,
        role_id=None,
        channel_id=555,
        status=RotationStatus.STOPPED,
        horizon_end_utc=None,
        sticky_message_id=None,
        started_at=None,
        leader_ids=(100,),
        member_count=2,
        teams=(team,),
    )

    inline_teams = format_rotation_info_teams(summary=stopped_summary, display_names=names)
    assert "• **Main** - Assigned: [Alice](https://discord.com/users/100) (2h)" in inline_teams
    assert "• **Support** - Assigned: [Bob](https://discord.com/users/200)\n" in inline_teams
    assert "• **Flex** - Assigned: [Bob](https://discord.com/users/200) • 2 priority" in inline_teams
    assert "• **Bench** - OPEN" in inline_teams
    _assert_no_em_dash(inline_teams)

    inspector_text = format_rotation_team_inspector(
        team=team,
        slots=team.slots,
        status=RotationStatus.STOPPED,
        display_names=names,
    )
    assert "• **Main** - Assigned: [Alice](https://discord.com/users/100) (2h)" in inspector_text
    assert "• **Support** - Assigned: [Bob](https://discord.com/users/200)\n" in inspector_text
    assert "• **Bench** - OPEN" in inspector_text
    _assert_no_em_dash(inspector_text)

    header_text, channel_text, leaders_text, teams_text = build_rotation_info_sections(
        summary=stopped_summary,
        display_names=names,
    )
    total_chars = sum(len(part) for part in (header_text, channel_text, leaders_text, teams_text) if part is not None)
    assert total_chars < MAX_LAYOUT_VIEW_TEXT_CHARS
    assert "Assigned: [Alice](https://discord.com/users/100) (2h)" in teams_text
    assert "Assigned: [Bob](https://discord.com/users/200)" in teams_text


def test_format_shared_rotation_heading_slot_label_and_bounded_bullet_section() -> None:
    heading_plain = format_rotation_card_heading(
        title="Slot Assigned",
        alias="hene",
        name="Henesys [Map]",
    )
    assert heading_plain == "## Slot Assigned - [hene] Henesys \\[Map\\]"
    _assert_no_em_dash(heading_plain)

    heading_status = format_rotation_card_heading(
        title="Rotation Started",
        alias="hene",
        name="Henesys Map",
        status=RotationStatus.RUNNING,
    )
    assert heading_status == "## Rotation Started - [hene] Henesys Map `Running`"
    _assert_no_em_dash(heading_status)

    assert format_rotation_slot_label(slot_name="Main*1") == "**Main\\*1**"
    assert format_rotation_slot_label(slot_name="Main", team_name="ch[20]") == "**[ch\\[20\\]] Main**"

    assert (
        format_bounded_bullet_section(
            heading="### Items",
            lines=(),
            max_chars=100,
            item_singular="item",
        )
        is None
    )
    assert (
        format_bounded_bullet_section(
            heading="### Items",
            lines=("• one",),
            max_chars=0,
            item_singular="item",
        )
        is None
    )

    unbounded = format_bounded_bullet_section(
        heading="### Items",
        lines=("• one", "• two"),
        max_chars=None,
        item_singular="item",
    )
    assert unbounded == "### Items\n• one\n• two"

    # Greedy packing: fits 2 lines + singular tail ("1 more item"), and 1 line + plural tail ("2 more items").
    lines = ("• alpha", "• bravo", "• charlie_extra_long_line")
    singular_tail = format_bounded_bullet_section(
        heading="### Items",
        lines=lines,
        max_chars=len("### Items\n• alpha\n• bravo\n-# (+1 more item)"),
        item_singular="item",
    )
    assert singular_tail == "### Items\n• alpha\n• bravo\n-# (+1 more item)"

    plural_tail = format_bounded_bullet_section(
        heading="### Items",
        lines=lines,
        max_chars=len("### Items\n• alpha\n-# (+2 more items)"),
        item_singular="item",
    )
    assert plural_tail == "### Items\n• alpha\n-# (+2 more items)"

    # Compact omission notice fallback when no bullet line fits.
    compact_notice = format_bounded_bullet_section(
        heading="### Items",
        lines=("• very long bullet line", "• second long bullet line"),
        max_chars=len("### Items\n-# 2 items omitted due to length."),
        item_singular="item",
    )
    assert compact_notice == "### Items\n-# 2 items omitted due to length."

    # Short tail fallback when even the compact omission notice does not fit.
    short_tail = format_bounded_bullet_section(
        heading="### Items",
        lines=("• very long bullet line", "• second long bullet line"),
        max_chars=len("-# (+2 items)"),
        item_singular="item",
    )
    assert short_tail == "-# (+2 items)"

    assert (
        format_bounded_bullet_section(
            heading="### Items",
            lines=("• very long bullet line",),
            max_chars=5,
            item_singular="item",
        )
        is None
    )
