"""Tests for `views/rotation_v2/formatting/shifts.py`."""

from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

from data.rotation_v2.constants import RotationFillReason, RotationStatus
from services.rotation_v2.checkins import ConfirmCheckinResult, DeclineCheckinResult, OpenedCheckin
from services.rotation_v2.claims import ClaimableGapOption, ClaimSlotResult
from services.rotation_v2.cover import (
    CoverRequestMode,
    DropCoverResult,
    KeepCoverResult,
    RequestCoverResult,
)
from services.rotation_v2.sticky import ClaimableGapDescriptor
from services.rotation_v2.vacate import VacateBlocksResult
from tests.views.rotation_v2.helpers import (
    BASE_NOW,
    BASE_WINDOW_START,
    make_checkin,
    make_fill,
    make_rotation,
    make_schedule_result,
    make_slot,
    make_team,
)
from views.rotation_v2.formatting.common import MAX_LAYOUT_VIEW_TEXT_CHARS
from views.rotation_v2.formatting.shifts import (
    format_checkin_confirmed_card,
    format_checkin_declined_card,
    format_checkin_expired_card,
    format_checkin_prompt_card,
    format_claim_completed_card,
    format_claim_gap_option_text,
    format_cover_drop_confirm_text,
    format_cover_dropped_card,
    format_cover_future_released_notice,
    format_cover_kept_card,
    format_cover_request_ephemeral_notice,
    format_fill_expired_card,
    format_fill_request_card,
    format_schedule_fallback_embed,
    format_schedule_timezone_label,
    format_sticky_board_card,
)


def test_checkin_cards():
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)
    checkin = make_checkin(rotation_id=rot.id, slot_id=slot.id, user_id=10)

    prompt = format_checkin_prompt_card(
        rotation=rot,
        opened=OpenedCheckin(checkin=checkin, slot=slot, team_name=team.name),
    )
    assert "<@10>" in prompt and "\u2014" not in prompt

    confirmed = format_checkin_confirmed_card(
        result=ConfirmCheckinResult(
            rotation=rot,
            checkin=checkin,
            slot=slot,
            team_name=team.name,
            confirmed_blocks=(),
        )
    )
    assert "Confirmed" in confirmed

    declined = format_checkin_declined_card(
        result=DeclineCheckinResult(
            rotation=rot,
            checkin=checkin,
            slot=slot,
            team_name=team.name,
            vacate_result=VacateBlocksResult(rotation=rot, has_imminent_open_gaps=True),
        )
    )
    assert "Declined" in declined and "open for claims" in declined

    expired = format_checkin_expired_card(rotation=rot, checkin=checkin, slot_name=slot.name, team_name=team.name)
    assert "Expired" in expired and "<@10>" in expired


def test_cover_notices_and_cards():
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)
    fill = make_fill(rotation_id=rot.id, slot_id=slot.id, holder_user_id=10)

    for mode in CoverRequestMode:
        res = RequestCoverResult(
            rotation=rot,
            slot=slot,
            team_name=team.name,
            mode=mode,
            start_utc=BASE_WINDOW_START,
            end_utc=BASE_WINDOW_START + timedelta(hours=1),
            block_count=2,
        )
        msg = format_cover_request_ephemeral_notice(result=res)
        assert msg.strip() and "\u2014" not in msg

    future_res = RequestCoverResult(
        rotation=rot,
        slot=slot,
        team_name=team.name,
        mode=CoverRequestMode.FUTURE_RELEASE,
        start_utc=BASE_WINDOW_START + timedelta(hours=2),
        end_utc=BASE_WINDOW_START + timedelta(hours=3),
        block_count=2,
    )
    assert "<@10>" in format_cover_future_released_notice(result=future_res, requester_user_id=10)

    kept = format_cover_kept_card(
        result=KeepCoverResult(
            rotation=rot,
            fill_request=fill,
            slot=slot,
            team_name=team.name,
            restored_blocks=(),
        )
    )
    assert "keeping" in kept

    dropped_by_leader = format_cover_dropped_card(
        result=DropCoverResult(
            rotation=rot,
            fill_request=fill,
            slot=slot,
            team_name=team.name,
            vacate_result=VacateBlocksResult(rotation=rot, has_imminent_open_gaps=True),
        ),
        dropped_by_user_id=99,
    )
    assert "<@99>" in dropped_by_leader and "<@10>" in dropped_by_leader
    assert "Drop" in format_cover_drop_confirm_text(fill_request=fill, slot_name=slot.name)


def test_fill_request_cards_all_reasons_and_mention_caps():
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)

    for reason in RotationFillReason:
        fill = make_fill(
            rotation_id=rot.id,
            slot_id=slot.id,
            holder_user_id=10 if reason is RotationFillReason.COVER_REQUESTED else None,
            reason=reason,
        )
        content = format_fill_request_card(
            rotation=rot,
            fill_request=fill,
            slot_name=slot.name,
            team_name=team.name,
            ping_user_ids=tuple(range(100, 115)),
            remaining_candidate_count=5,
        )
        assert len(content.text) < MAX_LAYOUT_VIEW_TEXT_CHARS
        assert len(content.mention_user_ids) == 15
        assert "\u2014" not in content.text

    empty_fill = make_fill(rotation_id=rot.id, slot_id=slot.id, holder_user_id=None)
    empty_content = format_fill_request_card(
        rotation=rot,
        fill_request=empty_fill,
        slot_name=slot.name,
        team_name=team.name,
        ping_user_ids=(),
    )
    assert empty_content.mention_user_ids == ()
    assert "Open Slot" in empty_content.text
    assert "Opening Ended" in format_fill_expired_card(rotation=rot, fill_request=empty_fill, slot_name=slot.name)


def test_claim_and_sticky_board_formatting():
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)

    claim_res = ClaimSlotResult(
        rotation=rot,
        slot=slot,
        team_name=team.name,
        claimer_user_id=20,
        claim_start_utc=BASE_WINDOW_START,
        claim_end_utc=BASE_WINDOW_START + timedelta(hours=1),
        block_count=2,
        was_needs_cover=True,
        outgoing_holder_user_id=10,
        starts_new_stint=True,
        written_blocks=(),
    )
    claim_card = format_claim_completed_card(result=claim_res)
    assert "<@20>" in claim_card and "<@10>" in claim_card

    gap = ClaimableGapDescriptor(
        slot_id=uuid4(),
        team_name="A" * 50,
        slot_name="B" * 30,
        gap_start_utc=BASE_WINDOW_START,
        gap_end_utc=BASE_WINDOW_START + timedelta(hours=2),
        is_needs_cover=True,
    )
    label, desc = format_claim_gap_option_text(
        option=ClaimableGapOption(gap=gap, max_claimable_blocks=4, starts_new_stint=True),
        has_multiple_teams=True,
    )
    assert len(label) <= 100 and len(desc) <= 100 and "Needs Cover" in desc

    gaps = tuple(
        ClaimableGapDescriptor(
            slot_id=uuid4(),
            team_name="Team 1",
            slot_name=f"Slot {idx}",
            gap_start_utc=BASE_WINDOW_START,
            gap_end_utc=BASE_WINDOW_START + timedelta(hours=1),
            is_needs_cover=(idx % 2 == 0),
        )
        for idx in range(30)
    )
    board = format_sticky_board_card(rotation=rot, claimable_gaps=gaps, has_multiple_teams=True)
    assert len(board) < MAX_LAYOUT_VIEW_TEXT_CHARS
    assert "+5 more open slots" in board


def test_schedule_timezone_label_and_fallback_embed():
    assert format_schedule_timezone_label(timezone=None, now_utc=BASE_NOW) == "UTC"
    assert format_schedule_timezone_label(timezone="Invalid/Zone", now_utc=BASE_NOW) == "UTC"
    la_label = format_schedule_timezone_label(timezone="America/Los_Angeles", now_utc=BASE_NOW)
    assert "America/Los_Angeles" in la_label

    running = make_schedule_result(status=RotationStatus.RUNNING)
    embed = format_schedule_fallback_embed(
        result=running,
        player_labels={10: "Alice", 20: "Bob", 30: "Charlie"},
        timezone="UTC",
    )
    assert embed.description is not None
    assert (
        "12pm-3pm **Alice** | 3pm-5pm **Bob** [Needs Cover] | 5pm-6pm `OPEN` | 6pm-9pm Charlie? | 9pm-12am `OPEN`"
        in embed.description
    )

    empty_team = make_schedule_result(team_count=0, include_slots=False)
    empty_embed = format_schedule_fallback_embed(result=empty_team, player_labels={})
    assert empty_embed.description is not None and "No teams" in empty_embed.description

    markdown_result = replace(
        running,
        rotation=make_rotation(
            alias="a_b*",
            name="*Boss* __Raid__ [1]",
            status=RotationStatus.RUNNING,
        ),
    )
    markdown_embed = format_schedule_fallback_embed(result=markdown_result, player_labels={})
    assert markdown_embed.title == r"[a_b\*] \*Boss\* \_\_Raid\_\_ \[1\] - Schedule (Running)"
