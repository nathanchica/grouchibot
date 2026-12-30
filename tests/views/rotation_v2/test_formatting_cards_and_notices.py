"""Tests for rotation v2 formatting common, cards, notices, lifecycle, and overrides."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from data.rotation_v2.constants import (
    RotationAccess,
    RotationBlockState,
    RotationStatus,
)
from data.rotation_v2.types import (
    RotationListEntry,
    RotationListPage,
    RotationSlotSummary,
    RotationTeamSummary,
)
from services.rotation_v2.constants import RotationMemberRemoveReason, RotationStopReason
from services.rotation_v2.effects import EffectDispatchResult
from services.rotation_v2.eligibility import RotationEligibilityFailure
from services.rotation_v2.leaders import DemoteLeadersResult, PromoteLeadersResult
from services.rotation_v2.lifecycle import (
    AcceptedSeedShift,
    SkippedSeedReason,
    SkippedSeedWarning,
    StartRotationResult,
    StopRotationResult,
)
from services.rotation_v2.members import (
    AddMembersResult,
    IneligibleMemberDetail,
    JoinRotationResult,
    RemoveMemberResult,
)
from services.rotation_v2.overrides.assign import AssignSlotResult
from services.rotation_v2.overrides.common import DisplacedShiftSpan
from services.rotation_v2.overrides.seeds import ClearSlotSeedResult, SetSlotSeedResult
from services.rotation_v2.overrides.swap import SwapSlotsResult
from services.rotation_v2.overrides.unassign import SlotUnassignContext, UnassignSlotResult
from services.rotation_v2.queries import (
    RotationAvailabilityResult,
    RotationAvailableMemberEntry,
    RotationRosterEntry,
    RotationRosterPageResult,
)
from services.rotation_v2.rotations import (
    CreateRotationResult,
    DeleteRotationResult,
    EditRotationResult,
    MoveRotationChannelResult,
)
from services.rotation_v2.slots import (
    CreateSlotResult,
    DeleteSlotResult,
    RenameSlotResult,
    UpdateSlotPrioritiesResult,
)
from services.rotation_v2.teams import CreateTeamResult, DeleteTeamResult, RenameTeamResult
from services.rotation_v2.vacate import VacateBlocksResult
from tests.handlers.rotation_v2.helpers import make_opened_fill
from tests.views.rotation_v2.helpers import (
    BASE_NOW,
    BASE_WINDOW_START,
    make_block,
    make_rotation,
    make_session,
    make_slot,
    make_summary,
    make_team,
)
from views.rotation_v2.formatting.cards import (
    build_rotation_info_sections,
    build_rotation_team_inspector_sections,
    format_rotation_availability_body,
    format_rotation_availability_header,
    format_rotation_list_body,
    format_rotation_members_roster,
    format_rotation_slot_state,
)
from views.rotation_v2.formatting.common import (
    MAX_LAYOUT_VIEW_TEXT_CHARS,
    format_rotation_access_label,
    format_rotation_block_duration,
    format_rotation_duration_seconds,
    format_rotation_playtime_seconds,
    format_rotation_status_label,
    sum_section_chars,
)
from views.rotation_v2.formatting.lifecycle import (
    build_rotation_started_sections,
    format_rotation_stopped_card,
)
from views.rotation_v2.formatting.notices import (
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
from views.rotation_v2.formatting.overrides import (
    build_rotation_slots_swapped_sections,
    format_rotation_slot_assigned_card,
    format_rotation_slot_seed_cleared_message,
    format_rotation_slot_seeded_message,
    format_rotation_slot_unassign_confirm_card,
    format_rotation_slot_unassigned_card,
)


def test_common_labels_and_durations():
    assert format_rotation_status_label(status=RotationStatus.RUNNING) == "Running"
    assert format_rotation_status_label(status=RotationStatus.STOPPED) == "Stopped"
    assert format_rotation_access_label(access=RotationAccess.PUBLIC) == "Public"
    assert format_rotation_access_label(access=RotationAccess.PRIVATE) == "Private"
    assert format_rotation_block_duration(block_count=1) == "30m"
    assert format_rotation_block_duration(block_count=3) == "1h 30m"
    assert format_rotation_block_duration(block_count=36) == "18h"
    assert format_rotation_duration_seconds(seconds=45) == "45s"
    assert format_rotation_duration_seconds(seconds=5400) == "1h 30m"
    assert format_rotation_playtime_seconds(seconds=0) == "0m"
    assert format_rotation_playtime_seconds(seconds=30) == "<1m"
    assert format_rotation_playtime_seconds(seconds=3900) == "1h 5m"


def test_cards_info_sections_inline_compact_and_budget_clamp():
    rot = make_rotation(status=RotationStatus.RUNNING, access=RotationAccess.PRIVATE)
    summary = make_summary(rotation=rot)
    sections = build_rotation_info_sections(summary=summary, display_names={"1": "Leader", "10": "Alice"})
    assert sum_section_chars(sections=sections) < MAX_LAYOUT_VIEW_TEXT_CHARS
    assert "Private" in sections[0]
    assert "Top Platform" in sections[3]

    # Adversarial 25 teams x 25 slots forces compact summary + strict < 4,000 char bound.
    big_teams: list[RotationTeamSummary] = []
    for t_idx in range(25):
        team_id = uuid4()
        slots = tuple(
            RotationSlotSummary(
                slot_id=uuid4(),
                team_id=team_id,
                name=f"Platform Number {s_idx} Long Name",
                sort_order=s_idx,
                active_user_id=1000 + s_idx,
                active_state=RotationBlockState.NEEDS_COVER,
            )
            for s_idx in range(25)
        )
        big_teams.append(
            RotationTeamSummary(
                team_id=team_id,
                name=f"Very Long Team Name Number {t_idx} Extra Text",
                sort_order=t_idx,
                slot_count=25,
                slots=slots,
                active_slot_count=25,
            )
        )
    big_summary = make_summary(rotation=rot, leader_ids=tuple(range(1, 26)), teams=tuple(big_teams))
    big_sections = build_rotation_info_sections(summary=big_summary)
    assert sum_section_chars(sections=big_sections) < MAX_LAYOUT_VIEW_TEXT_CHARS
    assert "Select a team below" in big_sections[3]

    inspected = build_rotation_team_inspector_sections(
        summary=big_summary,
        team=big_teams[0],
        slots=big_teams[0].slots,
    )
    assert sum_section_chars(sections=inspected) < MAX_LAYOUT_VIEW_TEXT_CHARS

    # Needs Cover badge and stopped pre-start seed badge.
    needs_cover_text = format_rotation_slot_state(
        slot=big_teams[0].slots[0],
        status=RotationStatus.RUNNING,
    )
    assert "[Needs Cover]" in needs_cover_text

    seeded_slot = RotationSlotSummary(
        slot_id=uuid4(),
        team_id=uuid4(),
        name="Top",
        sort_order=0,
        seeded_user_id=77,
        seeded_block_count=3,
    )
    assert "1h 30m" in format_rotation_slot_state(slot=seeded_slot, status=RotationStatus.STOPPED)


def test_cards_roster_list_and_availability():
    rot = make_rotation()
    roster_page = RotationRosterPageResult(
        rotation=rot,
        entries=(
            RotationRosterEntry(
                user_id=10,
                joined_at=BASE_NOW,
                is_leader=True,
                primary_character_name="NightLord",
                primary_character_level=140,
                total_playtime_seconds=7200,
            ),
        ),
        page=0,
        page_size=15,
        total_count=1,
        total_pages=1,
    )
    roster_text = format_rotation_members_roster(page_result=roster_page, display_names={"10": "Alice"})
    assert "NightLord" in roster_text and "Leader" in roster_text

    list_page = RotationListPage(
        entries=(
            RotationListEntry(
                rotation_id=rot.id,
                server_id=100,
                channel_id=200,
                name="Boss",
                alias="boss",
                access=RotationAccess.PRIVATE,
                status=RotationStatus.RUNNING,
                team_count=2,
                slot_count=4,
                member_count=10,
                leader_ids=(1,),
            ),
        ),
        page=0,
        page_size=25,
        total_count=1,
        total_pages=1,
    )
    list_text = format_rotation_list_body(list_page=list_page)
    assert "Private" in list_text and "2 teams" in list_text

    avail = RotationAvailabilityResult(
        rotation=rot,
        target_utc=BASE_NOW,
        is_now=True,
        requester_timezone="UTC",
        lookahead_days=7,
        total_member_count=3,
        entries=(
            RotationAvailableMemberEntry(
                user_id=10,
                available_until_utc=BASE_NOW + timedelta(hours=2),
                remaining=timedelta(hours=2),
                extends_beyond_lookahead=False,
                character_name="Hero",
                character_level=120,
            ),
        ),
    )
    assert "Available now" in format_rotation_availability_header(result=avail)
    body = format_rotation_availability_body(result=avail, display_names={"10": "Alice"})
    assert "Hero Lv. 120" in body and "2h" in body


def test_notices_all_crud_roster_and_skipped_seeds():
    rot = make_rotation()
    prev_rot = make_rotation(rotation_id=rot.id, alias="old")
    team = make_team(rotation_id=rot.id, name="Team Alpha")
    slot = make_slot(rotation_id=rot.id, team_id=team.id, name="Top")
    fx = EffectDispatchResult()

    assert "Created rotation" in format_rotation_created_message(
        result=CreateRotationResult(rotation=rot, default_team=team, leader_ids=(1,), effect_result=fx)
    )
    assert "renamed from `old`" in format_rotation_edited_message(
        result=EditRotationResult(previous=prev_rot, rotation=rot, changed=True, alias_changed=True, effect_result=fx)
    )
    assert "Moved rotation" in format_rotation_channel_updated_message(
        result=MoveRotationChannelResult(
            previous=prev_rot,
            rotation=rot,
            previous_channel_id=999,
            changed=True,
            effect_result=fx,
        )
    )
    assert "Deleted rotation" in format_rotation_deleted_message(
        result=DeleteRotationResult(rotation=rot, closed_sessions=(), effect_result=fx)
    )
    assert (
        format_rotation_display_update_failed_message(confirmation="Saved.")
        == "Saved.\nYour change went through, but I couldn't update the display."
    )
    assert (
        format_rotation_display_update_failed_message(confirmation="No changes.", changed=False)
        == "No changes.\nI couldn't update the display."
    )
    assert "NightLord" in format_rotation_joined_message(
        result=JoinRotationResult(rotation=rot, user_id=10, primary_character_name="NightLord")
    )
    rem = RemoveMemberResult(
        rotation=rot,
        removed_user_id=10,
        reason=RotationMemberRemoveReason.LEFT,
        self_removed=True,
        removed_from_roster=True,
        removed_priority_slot_ids=(),
        cleared_seed_slot_ids=(),
        vacated_blocks=(make_block(rotation_id=rot.id, slot_id=slot.id),),
        closed_sessions=(),
        cancelled_checkin_ids=(),
        cancelled_checkin_message_ids=(),
        cancelled_fill_ids=(),
        cancelled_fill_message_ids=(),
        fill_result=None,
    )
    assert "Freed 1 scheduled block" in format_rotation_left_message(result=rem)
    assert "Removed <@10>" in format_rotation_member_removed_message(result=rem)
    added = AddMembersResult(
        rotation=rot,
        added_user_ids=(10,),
        already_member_user_ids=(11,),
        ineligible_members=(IneligibleMemberDetail(user_id=12, failures=(RotationEligibilityFailure.TIMED_OUT,)),),
        active_character_names={10: "Hero"},
    )
    added_msg = format_rotation_members_added_message(result=added)
    assert "Hero" in added_msg and "<@11>" in added_msg and "timed out" in added_msg
    assert "Promoted" in format_rotation_leaders_promoted_message(
        result=PromoteLeadersResult(rotation=rot, promoted_user_ids=(10,), skipped_leader_ids=(), leader_ids=(10,))
    )
    assert "<@10> is already a rotation leader of" in format_rotation_leaders_promoted_message(
        result=PromoteLeadersResult(rotation=rot, promoted_user_ids=(), skipped_leader_ids=(10,), leader_ids=(10,))
    )
    assert "<@10> and <@11> are already rotation leaders of" in format_rotation_leaders_promoted_message(
        result=PromoteLeadersResult(
            rotation=rot,
            promoted_user_ids=(),
            skipped_leader_ids=(10, 11),
            leader_ids=(10, 11),
        )
    )
    assert "(Already leader: <@11>.)" in format_rotation_leaders_promoted_message(
        result=PromoteLeadersResult(
            rotation=rot,
            promoted_user_ids=(10,),
            skipped_leader_ids=(11,),
            leader_ids=(10, 11),
        )
    )
    assert "now has no leaders" in format_rotation_leaders_demoted_message(
        result=DemoteLeadersResult(
            rotation=rot,
            demoted_user_ids=(10,),
            skipped_non_leader_ids=(),
            remaining_leader_ids=(),
            became_leaderless=True,
        )
    )
    assert "<@10> is not a rotation leader of" in format_rotation_leaders_demoted_message(
        result=DemoteLeadersResult(
            rotation=rot,
            demoted_user_ids=(),
            skipped_non_leader_ids=(10,),
            remaining_leader_ids=(11,),
            became_leaderless=False,
        )
    )
    assert "<@10> and <@11> are not rotation leaders of" in format_rotation_leaders_demoted_message(
        result=DemoteLeadersResult(
            rotation=rot,
            demoted_user_ids=(),
            skipped_non_leader_ids=(10, 11),
            remaining_leader_ids=(12,),
            became_leaderless=False,
        )
    )
    assert "(Not leader: <@11>.)" in format_rotation_leaders_demoted_message(
        result=DemoteLeadersResult(
            rotation=rot,
            demoted_user_ids=(10,),
            skipped_non_leader_ids=(11,),
            remaining_leader_ids=(),
            became_leaderless=True,
        )
    )
    assert "Added team" in format_rotation_team_added_message(result=CreateTeamResult(rotation=rot, team=team))
    assert "Renamed team" in format_rotation_team_renamed_message(
        result=RenameTeamResult(rotation=rot, team=team, previous_name="Old Team", changed=True)
    )
    assert "2 slots" in format_rotation_team_deleted_message(
        result=DeleteTeamResult(rotation=rot, deleted_team=team, deleted_slot_count=2, closed_sessions=())
    )
    assert "Added slot" in format_rotation_slot_added_message(
        result=CreateSlotResult(rotation=rot, team=team, slot=slot)
    )
    assert "Renamed slot" in format_rotation_slot_renamed_message(
        result=RenameSlotResult(rotation=rot, team=team, slot=slot, previous_name="Old Slot", changed=True)
    )
    assert "Removed slot" in format_rotation_slot_deleted_message(
        result=DeleteSlotResult(rotation=rot, team=team, deleted_slot=slot)
    )
    assert "Updated priority" in format_rotation_slot_priorities_updated_message(
        result=UpdateSlotPrioritiesResult(
            rotation=rot,
            team=team,
            slot=slot,
            previous_priority_user_ids=(),
            priority_user_ids=(10, 11),
            changed=True,
        )
    )

    warnings = tuple(
        SkippedSeedWarning(
            slot=slot,
            team_name=team.name,
            user_id=100 + idx,
            block_count=2,
            reason=reason,
            eligibility_failures=(RotationEligibilityFailure.MISSING_TIMEZONE,)
            if reason is SkippedSeedReason.INELIGIBLE
            else (),
        )
        for idx, reason in enumerate(SkippedSeedReason)
    )
    warn_text = format_rotation_skipped_seed_warnings(warnings=warnings, max_chars=None)
    assert warn_text is not None and "\u2014" not in warn_text


def test_lifecycle_start_and_stop_cards():
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)
    sess = make_session(rotation_id=rot.id, slot_id=slot.id, user_id=10)
    seed = AcceptedSeedShift(
        slot=slot,
        team_name=team.name,
        user_id=10,
        start_utc=BASE_NOW,
        end_utc=BASE_NOW + timedelta(hours=2),
        block_count=4,
        session=sess,
    )
    start_res = StartRotationResult(
        rotation=rot,
        accepted_seeds=(seed,),
        skipped_seeds=(),
        fill_result=None,
        opened_fills=(),
        has_imminent_open_gaps=True,
        effect_result=EffectDispatchResult(),
    )
    sections = build_rotation_started_sections(result=start_res)
    assert sections.mention_user_ids == (10,)
    assert sum_section_chars(sections=(sections.header_text, sections.assignments_text, sections.warnings_text)) < 4000

    one_open_fill = make_opened_fill(rotation=rot, slot=make_slot(rotation_id=rot.id, team_id=team.id))
    two_open_fill = make_opened_fill(rotation=rot, slot=make_slot(rotation_id=rot.id, team_id=team.id))
    single_open_sections = build_rotation_started_sections(
        result=StartRotationResult(
            rotation=rot,
            accepted_seeds=(),
            skipped_seeds=(),
            fill_result=None,
            opened_fills=(one_open_fill,),
            has_imminent_open_gaps=True,
            effect_result=EffectDispatchResult(),
        )
    )
    assert "1 opening starting now or soon is open for claims below." in single_open_sections.assignments_text
    multi_open_sections = build_rotation_started_sections(
        result=StartRotationResult(
            rotation=rot,
            accepted_seeds=(),
            skipped_seeds=(),
            fill_result=None,
            opened_fills=(one_open_fill, two_open_fill),
            has_imminent_open_gaps=True,
            effect_result=EffectDispatchResult(),
        )
    )
    assert "2 openings starting now or soon are open for claims below." in multi_open_sections.assignments_text

    for reason in RotationStopReason:
        stop_card = format_rotation_stopped_card(
            result=StopRotationResult(
                rotation=make_rotation(status=RotationStatus.STOPPED),
                reason=reason,
                closed_sessions=(sess,),
                deleted_block_count=10,
                cancelled_checkin_ids=(uuid4(),),
                cancelled_fill_ids=(uuid4(),),
                cancelled_checkin_message_ids=(),
                cancelled_fill_message_ids=(),
                effect_result=EffectDispatchResult(),
            )
        )
        assert "Rotation Stopped" in stop_card and "\u2014" not in stop_card


def test_overrides_seeds_assign_unassign_and_swap():
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot_a = make_slot(rotation_id=rot.id, team_id=team.id, name="Top", seeded_user_id=10, seeded_block_count=2)
    slot_b = make_slot(rotation_id=rot.id, team_id=team.id, name="Bottom")
    span = DisplacedShiftSpan(
        team_name=team.name,
        slot_id=slot_a.id,
        slot_name=slot_a.name,
        user_id=20,
        start_utc=BASE_WINDOW_START,
        end_utc=BASE_WINDOW_START + timedelta(hours=1),
        block_count=2,
    )

    seed_msg = format_rotation_slot_seeded_message(
        result=SetSlotSeedResult(
            rotation=rot,
            team=team,
            slot=slot_a,
            previous_seeded_user_id=None,
            previous_seeded_block_count=None,
            changed=True,
        )
    )
    assert "1h" in seed_msg
    clear_msg = format_rotation_slot_seed_cleared_message(
        result=ClearSlotSeedResult(
            rotation=rot,
            team=team,
            slot=slot_a,
            cleared=True,
            previous_seeded_user_id=10,
            previous_seeded_block_count=2,
        )
    )
    assert "<@10>" in clear_msg

    assign_card = format_rotation_slot_assigned_card(
        result=AssignSlotResult(
            rotation=rot,
            team=team,
            slot=slot_a,
            assigned_user_id=10,
            start_utc=BASE_WINDOW_START + timedelta(hours=2),
            end_utc=BASE_WINDOW_START + timedelta(hours=4),
            block_count=4,
            is_immediate=False,
            is_imminent=False,
            starts_new_stint=True,
            written_blocks=(),
            displaced_spans=(span,),
        )
    )
    assert "check-in prompt" in assign_card and "<@20>" in assign_card

    confirm_card = format_rotation_slot_unassign_confirm_card(
        context=SlotUnassignContext(
            rotation=rot,
            team=team,
            slot=slot_a,
            start_utc=BASE_WINDOW_START,
            end_utc=BASE_WINDOW_START + timedelta(hours=1),
            explicit_block_count=2,
            affected_spans=(span,),
            affected_block_count=2,
            has_active_or_imminent_blocks=True,
            has_future_blocks=True,
        )
    )
    assert "Warning:" in confirm_card and "I'll ping eligible teammates" in confirm_card

    unassign_card = format_rotation_slot_unassigned_card(
        result=UnassignSlotResult(
            rotation=rot,
            team=team,
            slot=slot_a,
            start_utc=BASE_WINDOW_START,
            end_utc=BASE_WINDOW_START + timedelta(hours=1),
            affected_spans=(span,),
            vacate_result=VacateBlocksResult(rotation=rot, has_imminent_open_gaps=True),
        )
    )
    assert "Slot Unassigned" in unassign_card and "claim board" in unassign_card

    # 2-way swap with many displaced spans must remain strictly < 4,000 characters.
    many_spans = tuple(
        DisplacedShiftSpan(
            team_name=team.name,
            slot_id=slot_b.id,
            slot_name=f"Slot {idx}",
            user_id=500 + idx,
            start_utc=datetime(2026, 12, 27, 12, 0, tzinfo=UTC) + timedelta(minutes=30 * (idx % 12)),
            end_utc=datetime(2026, 12, 27, 12, 30, tzinfo=UTC) + timedelta(minutes=30 * (idx % 12)),
            block_count=1,
        )
        for idx in range(120)
    )
    swap_sections = build_rotation_slots_swapped_sections(
        result=SwapSlotsResult(
            rotation=rot,
            team_a=team,
            slot_a=slot_a,
            team_b=team,
            slot_b=slot_b,
            moved_from_a_user_id=10,
            moved_from_a_end_utc=BASE_WINDOW_START + timedelta(hours=2),
            moved_from_b_user_id=20,
            moved_from_b_end_utc=BASE_WINDOW_START + timedelta(hours=3),
            written_blocks=(),
            displaced_spans=many_spans,
        )
    )
    assert sum_section_chars(sections=(swap_sections.summary_text, swap_sections.displaced_text)) < 4000
    assert "Slots Swapped" in swap_sections.summary_text

    # 1-way move into OPEN slot.
    move_sections = build_rotation_slots_swapped_sections(
        result=SwapSlotsResult(
            rotation=rot,
            team_a=team,
            slot_a=slot_a,
            team_b=team,
            slot_b=slot_b,
            moved_from_a_user_id=None,
            moved_from_a_end_utc=None,
            moved_from_b_user_id=20,
            moved_from_b_end_utc=BASE_WINDOW_START + timedelta(hours=2),
            written_blocks=(),
        )
    )
    assert "Slot Moved" in move_sections.summary_text and "OPEN" in move_sections.summary_text
