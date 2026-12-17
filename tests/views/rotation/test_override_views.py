from datetime import UTC, datetime, timedelta
from uuid import uuid4

import discord
import pytest

import views.rotation.formatting.overrides as overrides_formatting
from data.rotation.constants import RotationStatus
from services.rotation.types import (
    AssignRotationSlotOutcome,
    DisplacedShiftSummary,
    SwapRotationSlotsOutcome,
    UnassignRotationSlotOutcome,
)
from tests.factories import make_rotation, make_rotation_slot, make_rotation_team
from views.rotation.formatting.common import MAX_LAYOUT_VIEW_TEXT_CHARS
from views.rotation.formatting.overrides import (
    format_rotation_slot_assigned_card,
    format_rotation_slot_seed_cleared_message,
    format_rotation_slot_seeded_message,
    format_rotation_slot_unassigned_card,
)
from views.rotation.override_views import (
    RotationSlotAssignedView,
    RotationSlotsSwappedView,
    RotationSlotUnassignedView,
    build_rotation_slot_assigned_view,
    build_rotation_slot_unassigned_view,
    build_rotation_slots_swapped_view,
)


def _collect_text(item: object) -> str:
    if isinstance(item, discord.ui.TextDisplay):
        return item.content
    parts = [_collect_text(child) for child in getattr(item, "children", ())]
    return "\n".join(part for part in parts if part)


def _assert_no_em_dash(text: str) -> None:
    assert "—" not in text


def test_format_rotation_slot_seeded_and_cleared_messages() -> None:
    rot_id = uuid4()
    team_1 = make_rotation_team(rotation_id=rot_id, name="ch19", sort_order=1)
    slot_main = make_rotation_slot(team_id=team_1.id, name="Main")
    team_1.slots = [slot_main]
    single_rot = make_rotation(id=rot_id, name="Henesys Map", alias="hene", teams=[team_1])

    # Single-team rotation: no team prefix, with and without duration, fresh vs replaced vs same-user update.
    fresh_no_dur = format_rotation_slot_seeded_message(
        outcome=AssignRotationSlotOutcome(
            mode="seeded",
            rotation=single_rot,
            team=team_1,
            slot=slot_main,
            target_user_id=101,
        )
    )
    assert fresh_no_dur == (
        "Assigned <@101> to **Main**. This assignment will take effect when `/rotation start` runs."
    )
    _assert_no_em_dash(fresh_no_dur)

    replaced_with_dur = format_rotation_slot_seeded_message(
        outcome=AssignRotationSlotOutcome(
            mode="seeded",
            rotation=single_rot,
            team=team_1,
            slot=slot_main,
            target_user_id=202,
            seeded_duration_seconds=5400,
            previous_seeded_user_id=101,
        )
    )
    assert replaced_with_dur == (
        "Assigned <@202> to **Main** for **1h 30m**. "
        "Replaced previous assignment for <@101>. This assignment will take effect when `/rotation start` runs."
    )
    _assert_no_em_dash(replaced_with_dur)

    same_user_updated = format_rotation_slot_seeded_message(
        outcome=AssignRotationSlotOutcome(
            mode="seeded",
            rotation=single_rot,
            team=team_1,
            slot=slot_main,
            target_user_id=202,
            seeded_duration_seconds=7200,
            previous_seeded_user_id=202,
        )
    )
    assert same_user_updated == (
        "Updated assignment on **Main** for <@202> for **2h**. "
        "This assignment will take effect when `/rotation start` runs."
    )
    _assert_no_em_dash(same_user_updated)

    # Multi-team rotation includes escaped `[Team] Slot` label.
    team_2 = make_rotation_team(rotation_id=rot_id, name="ch[20]", sort_order=2)
    slot_sup = make_rotation_slot(team_id=team_2.id, name="Sup*1")
    team_2.slots = [slot_sup]
    multi_rot = make_rotation(id=rot_id, name="Henesys Map", alias="hene", teams=[team_1, team_2])

    multi_seeded = format_rotation_slot_seeded_message(
        outcome=AssignRotationSlotOutcome(
            mode="seeded",
            rotation=multi_rot,
            team=team_2,
            slot=slot_sup,
            target_user_id=303,
        )
    )
    assert "**[ch\\[20\\]] Sup\\*1**" in multi_seeded
    _assert_no_em_dash(multi_seeded)

    # Seed cleared messages: cleared with previous user, cleared without user, and already-empty slot.
    cleared_with_prev = format_rotation_slot_seed_cleared_message(
        outcome=UnassignRotationSlotOutcome(
            mode="seed_cleared",
            rotation=multi_rot,
            team=team_2,
            slot=slot_sup,
            cleared_seed=True,
            previous_seeded_user_id=303,
        )
    )
    assert cleared_with_prev == "Unassigned <@303> from **[ch\\[20\\]] Sup\\*1**."
    _assert_no_em_dash(cleared_with_prev)

    cleared_no_prev = format_rotation_slot_seed_cleared_message(
        outcome=UnassignRotationSlotOutcome(
            mode="seed_cleared",
            rotation=single_rot,
            team=team_1,
            slot=slot_main,
            cleared_seed=True,
            previous_seeded_user_id=None,
        )
    )
    assert cleared_no_prev == "Cleared assignment from **Main**."

    not_seeded = format_rotation_slot_seed_cleared_message(
        outcome=UnassignRotationSlotOutcome(
            mode="seed_cleared",
            rotation=single_rot,
            team=team_1,
            slot=slot_main,
            cleared_seed=False,
        )
    )
    assert not_seeded == "Slot **Main** does not have a player assigned."
    _assert_no_em_dash(not_seeded)

    with pytest.raises(ValueError, match="mode='seeded'"):
        format_rotation_slot_seeded_message(
            outcome=AssignRotationSlotOutcome(
                mode="assigned",
                rotation=single_rot,
                team=team_1,
                slot=slot_main,
                target_user_id=101,
            )
        )
    with pytest.raises(ValueError, match="mode='seed_cleared'"):
        format_rotation_slot_seed_cleared_message(
            outcome=UnassignRotationSlotOutcome(
                mode="unassigned",
                rotation=single_rot,
                team=team_1,
                slot=slot_main,
            )
        )


def test_build_rotation_slot_assigned_view_immediate_and_future() -> None:
    rot_id = uuid4()
    team_1 = make_rotation_team(rotation_id=rot_id, name="ch19", sort_order=1)
    team_2 = make_rotation_team(rotation_id=rot_id, name="ch20", sort_order=2)
    slot_main = make_rotation_slot(team_id=team_1.id, name="Main")
    team_1.slots = [slot_main]

    single_rot_id = uuid4()
    single_team = make_rotation_team(rotation_id=single_rot_id, name="ch19", sort_order=1)
    single_slot_a = make_rotation_slot(team_id=single_team.id, name="Main", sort_order=1)
    single_slot_b = make_rotation_slot(team_id=single_team.id, name="Support", sort_order=2)
    single_team.slots = [single_slot_a, single_slot_b]
    single_rot = make_rotation(
        id=single_rot_id,
        name="Henesys Map",
        alias="hene",
        status=RotationStatus.RUNNING,
        teams=[single_team],
    )
    multi_rot = make_rotation(
        id=rot_id,
        name="Henesys Map",
        alias="hene",
        status=RotationStatus.RUNNING,
        teams=[team_1, team_2],
    )

    start_utc = datetime(2026, 12, 16, 14, 0, tzinfo=UTC)
    end_utc = datetime(2026, 12, 16, 16, 0, tzinfo=UTC)

    # Immediate (<= 15m): pings target_user_id only; displaced user is noted but NOT pinged.
    immediate_outcome = AssignRotationSlotOutcome(
        mode="assigned",
        rotation=single_rot,
        team=single_team,
        slot=single_slot_a,
        target_user_id=101,
        start_utc=start_utc,
        end_utc=end_utc,
        should_ping_target=True,
        displaced_shifts=(
            DisplacedShiftSummary(
                team_name="ch19",
                slot_name="Main",
                user_id=101,
                start_utc=start_utc,
                end_utc=end_utc,
            ),
            DisplacedShiftSummary(
                team_name="ch19",
                slot_name="Main",
                user_id=202,
                start_utc=start_utc + timedelta(hours=1),
                end_utc=end_utc,
            ),
        ),
    )
    view_imm, mentions_imm = build_rotation_slot_assigned_view(outcome=immediate_outcome, embed_color=0x224466)
    try:
        assert isinstance(view_imm, RotationSlotAssignedView)
        assert view_imm.timeout is None
        assert view_imm.container.accent_color == 0x224466
        assert view_imm.content_length() < MAX_LAYOUT_VIEW_TEXT_CHARS
        rendered_imm = _collect_text(view_imm.container)
        _assert_no_em_dash(rendered_imm)
        assert "## Slot Assigned - [hene] Henesys Map" in rendered_imm
        assert (
            f"• **Main** - <@101> (<t:{int(start_utc.timestamp())}:t> - <t:{int(end_utc.timestamp())}:t>)"
            in rendered_imm
        )
        assert "Replaced previous assignment for <@202>." in rendered_imm
        assert mentions_imm.roles is False
        assert mentions_imm.everyone is False
        assert mentions_imm.replied_user is False
        assert isinstance(mentions_imm.users, list)
        assert [obj.id for obj in mentions_imm.users] == [101]
    finally:
        view_imm.stop()

    # Future (> 15m): AllowedMentions.none(), multi-team prefix, relative start timestamp.
    future_outcome = AssignRotationSlotOutcome(
        mode="assigned",
        rotation=multi_rot,
        team=team_1,
        slot=slot_main,
        target_user_id=101,
        start_utc=start_utc,
        end_utc=end_utc,
        should_ping_target=False,
    )
    view_fut, mentions_fut = build_rotation_slot_assigned_view(outcome=future_outcome)
    try:
        assert view_fut.content_length() < MAX_LAYOUT_VIEW_TEXT_CHARS
        rendered_fut = _collect_text(view_fut.container)
        _assert_no_em_dash(rendered_fut)
        assert "**[ch19] Main**" in rendered_fut
        assert f"starts <t:{int(start_utc.timestamp())}:R>" in rendered_fut
        assert "Replaced previous" not in rendered_fut
        assert mentions_fut.users is False
        assert mentions_fut.roles is False
        assert mentions_fut.everyone is False
        assert mentions_fut.replied_user is False
    finally:
        view_fut.stop()

    # Adversarial displaced users + max-length markdown-heavy names stay strictly < 4,000 chars.
    adv_team = make_rotation_team(rotation_id=rot_id, name="*" * 50, sort_order=1)
    adv_slot = make_rotation_slot(team_id=adv_team.id, name="[" * 30)
    adv_team.slots = [adv_slot]
    adv_rot = make_rotation(
        id=rot_id,
        name="*" * 50,
        alias="_" * 8,
        status=RotationStatus.RUNNING,
        teams=[adv_team, team_2],
    )
    adv_displaced = tuple(
        DisplacedShiftSummary(
            team_name="*" * 50,
            slot_name="[" * 30,
            user_id=400_000_000_000_000_000 + idx,
            start_utc=start_utc,
            end_utc=end_utc,
        )
        for idx in range(40)
    )
    view_adv, mentions_adv = build_rotation_slot_assigned_view(
        outcome=AssignRotationSlotOutcome(
            mode="assigned",
            rotation=adv_rot,
            team=adv_team,
            slot=adv_slot,
            target_user_id=100_000_000_000_000_001,
            start_utc=start_utc,
            end_utc=end_utc,
            should_ping_target=True,
            displaced_shifts=adv_displaced,
        )
    )
    try:
        assert view_adv.content_length() < MAX_LAYOUT_VIEW_TEXT_CHARS
        rendered_adv = _collect_text(view_adv.container)
        _assert_no_em_dash(rendered_adv)
        assert "(+30 more)" in rendered_adv
        assert isinstance(mentions_adv.users, list)
        assert [obj.id for obj in mentions_adv.users] == [100_000_000_000_000_001]
    finally:
        view_adv.stop()

    # Multiple displaced shifts for a single other user pluralize "assignments".
    multi_disp_text = format_rotation_slot_assigned_card(
        outcome=AssignRotationSlotOutcome(
            mode="assigned",
            rotation=single_rot,
            team=single_team,
            slot=single_slot_a,
            target_user_id=101,
            start_utc=start_utc,
            end_utc=end_utc,
            should_ping_target=True,
            displaced_shifts=(
                DisplacedShiftSummary(
                    team_name="ch19",
                    slot_name="Main",
                    user_id=202,
                    start_utc=start_utc,
                    end_utc=start_utc + timedelta(hours=1),
                ),
                DisplacedShiftSummary(
                    team_name="ch19",
                    slot_name="Main",
                    user_id=202,
                    start_utc=start_utc + timedelta(hours=1),
                    end_utc=end_utc,
                ),
            ),
        )
    )
    assert "Replaced previous assignments for <@202>." in multi_disp_text

    with pytest.raises(ValueError, match="mode='assigned'"):
        format_rotation_slot_assigned_card(
            outcome=AssignRotationSlotOutcome(
                mode="seeded",
                rotation=single_rot,
                team=single_team,
                slot=single_slot_a,
                target_user_id=101,
                start_utc=start_utc,
                end_utc=end_utc,
            )
        )

    with pytest.raises(ValueError, match="start_utc and end_utc"):
        build_rotation_slot_assigned_view(
            outcome=AssignRotationSlotOutcome(
                mode="assigned",
                rotation=single_rot,
                team=single_team,
                slot=single_slot_a,
                target_user_id=101,
            )
        )


def test_build_rotation_slot_unassigned_view() -> None:
    rot_id = uuid4()
    team_1 = make_rotation_team(rotation_id=rot_id, name="ch19", sort_order=1)
    team_2 = make_rotation_team(rotation_id=rot_id, name="ch20", sort_order=2)
    slot_main = make_rotation_slot(team_id=team_1.id, name="Main")
    team_1.slots = [slot_main]
    multi_rot = make_rotation(
        id=rot_id,
        name="Henesys Map",
        alias="hene",
        status=RotationStatus.RUNNING,
        teams=[team_1, team_2],
    )
    start_utc = datetime(2026, 12, 16, 14, 0, tzinfo=UTC)
    end_utc = datetime(2026, 12, 16, 18, 0, tzinfo=UTC)

    view = build_rotation_slot_unassigned_view(
        outcome=UnassignRotationSlotOutcome(
            mode="unassigned",
            rotation=multi_rot,
            team=team_1,
            slot=slot_main,
            removed_user_id=202,
            vacated_start_utc=start_utc,
            vacated_end_utc=end_utc,
        ),
        embed_color=0x335577,
    )
    try:
        assert isinstance(view, RotationSlotUnassignedView)
        assert view.timeout is None
        assert view.container.accent_color == 0x335577
        assert view.content_length() < MAX_LAYOUT_VIEW_TEXT_CHARS
        rendered = _collect_text(view.container)
        _assert_no_em_dash(rendered)
        assert "## Slot Unassigned - [hene] Henesys Map" in rendered
        expected_line = (
            "• **[ch19] Main** - Removed <@202> "
            f"(<t:{int(start_utc.timestamp())}:t> - <t:{int(end_utc.timestamp())}:t>)"
        )
        assert expected_line in rendered
        assert "recomputed" in rendered
    finally:
        view.stop()

    with pytest.raises(ValueError, match="mode='unassigned'"):
        format_rotation_slot_unassigned_card(
            outcome=UnassignRotationSlotOutcome(
                mode="seed_cleared",
                rotation=multi_rot,
                team=team_1,
                slot=slot_main,
                removed_user_id=202,
                vacated_start_utc=start_utc,
                vacated_end_utc=end_utc,
            )
        )

    with pytest.raises(ValueError, match="removed_user_id"):
        build_rotation_slot_unassigned_view(
            outcome=UnassignRotationSlotOutcome(
                mode="unassigned",
                rotation=multi_rot,
                team=team_1,
                slot=slot_main,
            )
        )


def test_build_rotation_slots_swapped_view_two_way_and_single_move() -> None:
    rot_id = uuid4()
    team_1 = make_rotation_team(rotation_id=rot_id, name="ch19", sort_order=1)
    team_2 = make_rotation_team(rotation_id=rot_id, name="ch20", sort_order=2)
    slot_a = make_rotation_slot(team_id=team_1.id, name="Main", sort_order=1)
    slot_b = make_rotation_slot(team_id=team_2.id, name="Support", sort_order=1)
    team_1.slots = [slot_a]
    team_2.slots = [slot_b]

    multi_rot = make_rotation(
        id=rot_id,
        name="Henesys Map",
        alias="hene",
        status=RotationStatus.RUNNING,
        teams=[team_1, team_2],
    )
    single_rot_id = uuid4()
    single_team = make_rotation_team(rotation_id=single_rot_id, name="ch19", sort_order=1)
    single_slot_a = make_rotation_slot(team_id=single_team.id, name="Main", sort_order=1)
    single_slot_b = make_rotation_slot(team_id=single_team.id, name="Support", sort_order=2)
    single_team.slots = [single_slot_a, single_slot_b]
    single_rot = make_rotation(
        id=single_rot_id,
        name="Henesys Map",
        alias="hene",
        status=RotationStatus.RUNNING,
        teams=[single_team],
    )
    swapped_at = datetime(2026, 12, 16, 14, 15, tzinfo=UTC)
    end_a = datetime(2026, 12, 16, 18, 0, tzinfo=UTC)
    end_b = datetime(2026, 12, 16, 19, 30, tzinfo=UTC)
    disp_start = datetime(2026, 12, 16, 16, 0, tzinfo=UTC)
    disp_end = datetime(2026, 12, 16, 18, 0, tzinfo=UTC)

    # 1. Two-way cross-team swap with displaced upcoming shifts: only active holders pinged, never displaced users.
    two_way_outcome = SwapRotationSlotsOutcome(
        rotation=multi_rot,
        team_a=team_1,
        slot_a=slot_a,
        team_b=team_2,
        slot_b=slot_b,
        swapped_at=swapped_at,
        moved_from_a_user_id=101,
        moved_from_a_end_utc=end_a,
        moved_from_b_user_id=202,
        moved_from_b_end_utc=end_b,
        mention_user_ids=(101, 202),
        displaced_shifts=(
            DisplacedShiftSummary(
                team_name="ch20",
                slot_name="Support",
                user_id=901,
                start_utc=disp_start,
                end_utc=disp_end,
            ),
        ),
    )
    view_two, mentions_two = build_rotation_slots_swapped_view(outcome=two_way_outcome, embed_color=0x446688)
    try:
        assert isinstance(view_two, RotationSlotsSwappedView)
        assert view_two.timeout is None
        assert view_two.container.accent_color == 0x446688
        assert view_two.content_length() < MAX_LAYOUT_VIEW_TEXT_CHARS
        assert len(view_two.container.children) == 3

        rendered_two = _collect_text(view_two.container)
        _assert_no_em_dash(rendered_two)
        assert "## Slots Swapped - [hene] Henesys Map" in rendered_two
        assert f"• <@101> moved to **[ch20] Support** (until <t:{int(end_a.timestamp())}:t>)" in rendered_two
        assert f"• <@202> moved to **[ch19] Main** (until <t:{int(end_b.timestamp())}:t>)" in rendered_two
        assert "### Displaced Upcoming Shifts" in rendered_two
        assert (
            f"• **[ch20] Support** - <@901> (<t:{int(disp_start.timestamp())}:t> - <t:{int(disp_end.timestamp())}:t>)"
            in rendered_two
        )

        assert mentions_two.roles is False
        assert mentions_two.everyone is False
        assert mentions_two.replied_user is False
        assert isinstance(mentions_two.users, list)
        assert [obj.id for obj in mentions_two.users] == [101, 202]
    finally:
        view_two.stop()

    # 2. Single-holder move (a -> b into OPEN) with zero displaced shifts -> no Separator child.
    move_a_to_b = SwapRotationSlotsOutcome(
        rotation=single_rot,
        team_a=single_team,
        slot_a=single_slot_a,
        team_b=single_team,
        slot_b=single_slot_b,
        swapped_at=swapped_at,
        moved_from_a_user_id=101,
        moved_from_a_end_utc=end_a,
        moved_from_b_user_id=None,
        moved_from_b_end_utc=None,
        mention_user_ids=(101,),
    )
    view_ab, mentions_ab = build_rotation_slots_swapped_view(outcome=move_a_to_b)
    try:
        assert len(view_ab.container.children) == 1
        rendered_ab = _collect_text(view_ab.container)
        _assert_no_em_dash(rendered_ab)
        assert "## Slot Moved - [hene] Henesys Map" in rendered_ab
        assert f"• <@101> moved from **Main** to **Support** (until <t:{int(end_a.timestamp())}:t>)" in rendered_ab
        assert "• **Main** is now **OPEN**." in rendered_ab
        assert "Displaced Upcoming Shifts" not in rendered_ab
        assert isinstance(mentions_ab.users, list)
        assert [obj.id for obj in mentions_ab.users] == [101]
    finally:
        view_ab.stop()

    # 3. Single-holder move in reverse direction (b -> a into OPEN).
    move_b_to_a = SwapRotationSlotsOutcome(
        rotation=single_rot,
        team_a=single_team,
        slot_a=single_slot_a,
        team_b=single_team,
        slot_b=single_slot_b,
        swapped_at=swapped_at,
        moved_from_a_user_id=None,
        moved_from_a_end_utc=None,
        moved_from_b_user_id=202,
        moved_from_b_end_utc=end_b,
        mention_user_ids=(202,),
    )
    view_ba, mentions_ba = build_rotation_slots_swapped_view(outcome=move_b_to_a)
    try:
        rendered_ba = _collect_text(view_ba.container)
        assert f"• <@202> moved from **Support** to **Main** (until <t:{int(end_b.timestamp())}:t>)" in rendered_ba
        assert "• **Support** is now **OPEN**." in rendered_ba
        assert isinstance(mentions_ba.users, list)
        assert [obj.id for obj in mentions_ba.users] == [202]
    finally:
        view_ba.stop()

    with pytest.raises(ValueError, match="at least one moved user"):
        build_rotation_slots_swapped_view(
            outcome=SwapRotationSlotsOutcome(
                rotation=single_rot,
                team_a=single_team,
                slot_a=single_slot_a,
                team_b=single_team,
                slot_b=single_slot_b,
                swapped_at=swapped_at,
                moved_from_a_user_id=None,
                moved_from_a_end_utc=None,
                moved_from_b_user_id=None,
                moved_from_b_end_utc=None,
                mention_user_ids=(),
            )
        )


def test_build_rotation_slots_swapped_view_adversarial_displaced_and_safety_clamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rot_id = uuid4()
    team_1 = make_rotation_team(rotation_id=rot_id, name="*" * 50, sort_order=1)
    team_2 = make_rotation_team(rotation_id=rot_id, name="_" * 50, sort_order=2)
    slot_a = make_rotation_slot(team_id=team_1.id, name="[" * 30, sort_order=1)
    slot_b = make_rotation_slot(team_id=team_2.id, name="]" * 30, sort_order=1)
    team_1.slots = [slot_a]
    team_2.slots = [slot_b]

    adv_rot = make_rotation(
        id=rot_id,
        name="*" * 50,
        alias="_" * 8,
        status=RotationStatus.RUNNING,
        teams=[team_1, team_2],
    )
    swapped_at = datetime(2026, 12, 16, 14, 0, tzinfo=UTC)
    end_a = datetime(2026, 12, 16, 18, 0, tzinfo=UTC)
    end_b = datetime(2026, 12, 16, 20, 0, tzinfo=UTC)

    displaced_60 = tuple(
        DisplacedShiftSummary(
            team_name="*" * 50,
            slot_name="[" * 30,
            user_id=600_000_000_000_000_000 + idx,
            start_utc=swapped_at + timedelta(hours=idx + 1),
            end_utc=swapped_at + timedelta(hours=idx + 2),
        )
        for idx in range(60)
    )
    adv_outcome = SwapRotationSlotsOutcome(
        rotation=adv_rot,
        team_a=team_1,
        slot_a=slot_a,
        team_b=team_2,
        slot_b=slot_b,
        swapped_at=swapped_at,
        moved_from_a_user_id=100_000_000_000_000_001,
        moved_from_a_end_utc=end_a,
        moved_from_b_user_id=100_000_000_000_000_002,
        moved_from_b_end_utc=end_b,
        mention_user_ids=(100_000_000_000_000_001, 100_000_000_000_000_002),
        displaced_shifts=displaced_60,
    )

    view_adv, mentions_adv = build_rotation_slots_swapped_view(outcome=adv_outcome)
    try:
        assert view_adv.content_length() < MAX_LAYOUT_VIEW_TEXT_CHARS
        rendered_adv = _collect_text(view_adv.container)
        _assert_no_em_dash(rendered_adv)
        assert "### Displaced Upcoming Shifts" in rendered_adv
        assert "more displaced shift" in rendered_adv
        assert isinstance(mentions_adv.users, list)
        assert [obj.id for obj in mentions_adv.users] == [
            100_000_000_000_000_001,
            100_000_000_000_000_002,
        ]
    finally:
        view_adv.stop()

    # Force ultra-tight limit so displaced section is omitted cleanly with no dangling Separator.
    short_rot = make_rotation(
        id=rot_id,
        name="Henesys",
        alias="hene",
        status=RotationStatus.RUNNING,
        teams=[team_1, team_2],
    )
    tight_outcome = SwapRotationSlotsOutcome(
        rotation=short_rot,
        team_a=team_1,
        slot_a=make_rotation_slot(team_id=team_1.id, name="Main"),
        team_b=team_2,
        slot_b=make_rotation_slot(team_id=team_2.id, name="Support"),
        swapped_at=swapped_at,
        moved_from_a_user_id=101,
        moved_from_a_end_utc=end_a,
        moved_from_b_user_id=202,
        moved_from_b_end_utc=end_b,
        mention_user_ids=(101, 202),
        displaced_shifts=displaced_60[:10],
    )

    monkeypatch.setattr(overrides_formatting, "MAX_LAYOUT_VIEW_TEXT_CHARS", 400)
    view_tight, mentions_tight = build_rotation_slots_swapped_view(outcome=tight_outcome)
    try:
        assert view_tight.content_length() < 400
        assert isinstance(mentions_tight.users, list)
        assert [obj.id for obj in mentions_tight.users] == [101, 202]
    finally:
        view_tight.stop()

    monkeypatch.setattr(overrides_formatting, "MAX_LAYOUT_VIEW_TEXT_CHARS", 120)
    view_ultra, mentions_ultra = build_rotation_slots_swapped_view(outcome=tight_outcome)
    try:
        assert view_ultra.content_length() < 120
        assert len(view_ultra.container.children) == 1
        summary_display = view_ultra.container.children[0]
        assert isinstance(summary_display, discord.ui.TextDisplay)
        assert summary_display.content
        if isinstance(mentions_ultra.users, list):
            for obj in mentions_ultra.users:
                assert f"<@{obj.id}>" in summary_display.content
    finally:
        view_ultra.stop()


def test_build_rotation_slot_assigned_and_unassigned_tight_budget_truncation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rot_id = uuid4()
    team = make_rotation_team(rotation_id=rot_id, name="ch19", sort_order=1)
    slot = make_rotation_slot(team_id=team.id, name="Main")
    team.slots = [slot]
    rot = make_rotation(
        id=rot_id,
        name="Henesys Map",
        alias="hene",
        status=RotationStatus.RUNNING,
        teams=[team],
    )
    start_utc = datetime(2026, 12, 16, 14, 0, tzinfo=UTC)
    end_utc = datetime(2026, 12, 16, 16, 0, tzinfo=UTC)

    monkeypatch.setattr(overrides_formatting, "MAX_LAYOUT_VIEW_TEXT_CHARS", 50)

    assign_view, assign_mentions = build_rotation_slot_assigned_view(
        outcome=AssignRotationSlotOutcome(
            mode="assigned",
            rotation=rot,
            team=team,
            slot=slot,
            target_user_id=101,
            start_utc=start_utc,
            end_utc=end_utc,
            should_ping_target=True,
        )
    )
    try:
        assert assign_view.content_length() < 50
        # Truncation clipped `<@101>` before the bullet line, so AllowedMentions must not include 101.
        assert assign_mentions.users is False
    finally:
        assign_view.stop()

    unassign_view = build_rotation_slot_unassigned_view(
        outcome=UnassignRotationSlotOutcome(
            mode="unassigned",
            rotation=rot,
            team=team,
            slot=slot,
            removed_user_id=202,
            vacated_start_utc=start_utc,
            vacated_end_utc=end_utc,
        )
    )
    try:
        assert unassign_view.content_length() < 50
    finally:
        unassign_view.stop()
