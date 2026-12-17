import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import discord
import pytest
from sqlalchemy.exc import OperationalError

from data.metrics.constants import MetricOutcome
from data.rotation.models import RotationSlot
from handlers.common import get_command_metric_outcome
from handlers.rotation.slots import (
    handle_slash_rotation_slot_add,
    handle_slash_rotation_slot_assign,
    handle_slash_rotation_slot_priority,
    handle_slash_rotation_slot_remove,
    handle_slash_rotation_slot_rename,
    handle_slash_rotation_slot_swap,
    handle_slash_rotation_slot_unassign,
)
from services.availability.errors import AvailabilityError
from services.errors import AdminPermissionError
from services.rotation.errors import RotationError
from services.rotation.types import (
    AssignRotationSlotOutcome,
    CreateRotationSlotOutcome,
    DisplacedShiftSummary,
    OverlapConflictContext,
    RenameRotationSlotOutcome,
    RotationRef,
    SlotDeleteContext,
    SlotPriorityEditorData,
    SwapRotationSlotsOutcome,
    UnassignRotationSlotOutcome,
)
from tests.factories import make_rotation_team
from tests.handlers.rotation.helpers import (
    assert_allowed_mentions_none,
    make_bot,
    make_interaction,
    make_test_rotation,
)
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR, GUILD_ONLY_ERROR
from utils.interactions import DeferredNoticeMode, set_interaction_deferred_mode
from views.rotation.delete_view import SlotDeleteConfirmView
from views.rotation.override_views import (
    RotationSlotAssignedView,
    RotationSlotsSwappedView,
    RotationSlotUnassignedView,
)
from views.rotation.priority_view import SlotPriorityEditorView


def _make_slot(*, team_id, name: str = "Top Platform", sort_order: int = 1) -> RotationSlot:
    now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    return RotationSlot(
        id=uuid4(),
        team_id=team_id,
        name=name,
        sort_order=sort_order,
        created_at=now,
        updated_at=now,
    )


async def test_handle_slash_rotation_slot_add_rename_remove_and_priority_happy_paths():
    rotation = make_test_rotation()
    team = make_rotation_team(rotation_id=rotation.id, name="ch19", sort_order=1)
    slot = _make_slot(team_id=team.id, name="Top Platform")

    # /rotation slot add (omitted and explicit team)
    add_ix = make_interaction()
    add_outcome = CreateRotationSlotOutcome(rotation=rotation, team=team, slot=slot)
    with (
        patch("handlers.rotation.slots.add_rotation_slot", new=AsyncMock(return_value=add_outcome)) as mock_add,
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_slot_add(interaction=add_ix, name="Top Platform", team="ch19")
    add_ix.response.defer.assert_awaited_once_with(ephemeral=True)
    assert mock_add.await_args.kwargs["rotation"] == RotationRef.by_channel(555)
    assert mock_add.await_args.kwargs["name"] == "Top Platform"
    assert mock_add.await_args.kwargs["team"] == "ch19"
    add_kwargs = assert_allowed_mentions_none(add_ix.edit_original_response)
    assert "Added slot **Top Platform** to team **ch19**" in add_kwargs["embed"].description
    assert add_kwargs["embed"].color.value == 0x112233

    # /rotation slot rename
    renamed_slot = _make_slot(team_id=team.id, name="Top")
    rename_ix = make_interaction()
    rename_outcome = RenameRotationSlotOutcome(
        rotation=rotation,
        team=team,
        slot=renamed_slot,
        previous_name="Top Platform",
        changed=True,
    )
    with (
        patch("handlers.rotation.slots.rename_rotation_slot", new=AsyncMock(return_value=rename_outcome)) as mock_ren,
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_slot_rename(
            interaction=rename_ix,
            slot=str(slot.id),
            name="Top",
            team=None,
        )
    assert mock_ren.await_args.kwargs["slot"] == str(slot.id)
    assert mock_ren.await_args.kwargs["new_name"] == "Top"
    assert mock_ren.await_args.kwargs["team"] is None
    rename_kwargs = assert_allowed_mentions_none(rename_ix.edit_original_response)
    assert "Renamed slot **Top Platform** to **Top**" in rename_kwargs["embed"].description

    # /rotation slot remove mounts SlotDeleteConfirmView
    rem_ix = make_interaction()
    del_ctx = SlotDeleteContext(rotation=rotation, team=team, slot=slot, priority_count=2)
    with (
        patch("handlers.rotation.slots.prepare_slot_delete", new=AsyncMock(return_value=del_ctx)) as mock_prep,
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_slot_remove(interaction=rem_ix, slot="Top Platform", team="ch19")
    assert mock_prep.await_args.kwargs["slot"] == "Top Platform"
    assert mock_prep.await_args.kwargs["team"] == "ch19"
    rem_kwargs = assert_allowed_mentions_none(rem_ix.edit_original_response)
    del_view = rem_kwargs["view"]
    assert isinstance(del_view, SlotDeleteConfirmView)
    assert del_view.slot_id == slot.id
    assert del_view.team_id == team.id
    assert del_view.priority_count == 2
    assert del_view.is_ephemeral is True
    assert del_view.interaction is rem_ix
    assert del_view.author_id == rem_ix.user.id

    # /rotation slot priority mounts SlotPriorityEditorView
    prio_ix = make_interaction()
    editor_data = SlotPriorityEditorData(
        rotation=rotation,
        team=team,
        slot=slot,
        priority_user_ids=(222, 333),
        display_names={"222": "Alice", "333": "Bob"},
    )
    with (
        patch("handlers.rotation.slots.load_slot_priority_editor", new=AsyncMock(return_value=editor_data)) as mock_ed,
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_slot_priority(interaction=prio_ix, slot="Top Platform", team="ch19")
    assert mock_ed.await_args.kwargs["rotation"] == RotationRef.by_channel(555)
    assert mock_ed.await_args.kwargs["slot"] == "Top Platform"
    assert mock_ed.await_args.kwargs["team"] == "ch19"
    prio_kwargs = assert_allowed_mentions_none(prio_ix.edit_original_response)
    prio_view = prio_kwargs["view"]
    assert isinstance(prio_view, SlotPriorityEditorView)
    assert prio_view.slot_id == slot.id
    assert prio_view.priority_user_ids == (222, 333)
    assert prio_view.display_names == {"222": "Alice", "333": "Bob"}
    assert prio_view.is_ephemeral is True
    assert prio_view.interaction is prio_ix
    assert prio_view.author_id == prio_ix.user.id


async def test_handle_slash_rotation_slot_error_routing(caplog: pytest.LogCaptureFixture):
    # DM interaction is rejected upfront without calling service.
    dm_ix = make_interaction(guild_id=None, raw_guild_id=None)
    with patch("handlers.rotation.slots.add_rotation_slot", new=AsyncMock()) as mock_add:
        await handle_slash_rotation_slot_add(interaction=dm_ix, name="Top")
    mock_add.assert_not_awaited()
    assert get_command_metric_outcome(target=dm_ix) is MetricOutcome.REJECTED
    assert dm_ix.response.send_message.await_args.args[0] == GUILD_ONLY_ERROR

    # Missing channel ID resolves to CHANNEL_NOT_BOUND and marks REJECTED.
    no_chan_ix = make_interaction(channel_id=None, raw_channel_id=None)
    await handle_slash_rotation_slot_priority(interaction=no_chan_ix, slot="Top")
    assert get_command_metric_outcome(target=no_chan_ix) is MetricOutcome.REJECTED
    assert "not bound to a rotation" in no_chan_ix.edit_original_response.await_args.kwargs["content"]

    # Domain errors across slot operations mark REJECTED and format user messages.
    multi_team_ix = make_interaction()
    with patch(
        "handlers.rotation.slots.add_rotation_slot",
        new=AsyncMock(
            side_effect=RotationError.team_required_multi_team(
                alias="hene",
                available_team_names=("ch19", "ch20"),
            )
        ),
    ):
        await handle_slash_rotation_slot_add(interaction=multi_team_ix, name="Top")
    assert get_command_metric_outcome(target=multi_team_ix) is MetricOutcome.REJECTED
    assert "ch19" in multi_team_ix.edit_original_response.await_args.kwargs["content"]

    ambig_ix = make_interaction()
    with patch(
        "handlers.rotation.slots.load_slot_priority_editor",
        new=AsyncMock(
            side_effect=RotationError.slot_ambiguous(
                slot_name="Top",
                matching_team_names=("ch19", "ch20"),
            )
        ),
    ):
        await handle_slash_rotation_slot_priority(interaction=ambig_ix, slot="Top")
    assert get_command_metric_outcome(target=ambig_ix) is MetricOutcome.REJECTED
    assert "multiple teams" in ambig_ix.edit_original_response.await_args.kwargs["content"].lower()

    last_slot_ix = make_interaction()
    with patch(
        "handlers.rotation.slots.prepare_slot_delete",
        new=AsyncMock(side_effect=RotationError.last_slot_running(slot_name="Top", team_name="ch19", alias="hene")),
    ):
        await handle_slash_rotation_slot_remove(interaction=last_slot_ix, slot="Top")
    assert get_command_metric_outcome(target=last_slot_ix) is MetricOutcome.REJECTED
    assert "last slot while the rotation is running" in last_slot_ix.edit_original_response.await_args.kwargs["content"]

    # AdminPermissionError marks REJECTED.
    perm_ix = make_interaction()
    with patch(
        "handlers.rotation.slots.rename_rotation_slot",
        new=AsyncMock(side_effect=AdminPermissionError()),
    ):
        await handle_slash_rotation_slot_rename(interaction=perm_ix, slot="Top", name="Bottom")
    assert get_command_metric_outcome(target=perm_ix) is MetricOutcome.REJECTED
    assert perm_ix.edit_original_response.await_args.kwargs["content"] == ADMIN_PERMISSION_ERROR

    # Unexpected runtime exception marks ERROR and sanitizes to GENERIC_ERROR.
    err_ix = make_interaction()
    with (
        caplog.at_level(logging.ERROR, logger="handlers.rotation.slots"),
        patch("handlers.rotation.slots.load_slot_priority_editor", new=AsyncMock(side_effect=RuntimeError("boom"))),
    ):
        await handle_slash_rotation_slot_priority(interaction=err_ix, slot="Top")
    assert get_command_metric_outcome(target=err_ix) is MetricOutcome.ERROR
    assert err_ix.edit_original_response.await_args.kwargs["content"] == GENERIC_ERROR

    # Database error marks DB_ERROR and sanitizes to GENERIC_ERROR.
    db_ix = make_interaction()
    with (
        caplog.at_level(logging.ERROR, logger="handlers.rotation.slots"),
        patch(
            "handlers.rotation.slots.prepare_slot_delete",
            new=AsyncMock(side_effect=OperationalError("SELECT 1", {}, RuntimeError("db down"))),
        ),
    ):
        await handle_slash_rotation_slot_remove(interaction=db_ix, slot="Top")
    assert get_command_metric_outcome(target=db_ix) is MetricOutcome.DB_ERROR
    assert db_ix.edit_original_response.await_args.kwargs["content"] == GENERIC_ERROR


async def test_handle_slash_rotation_slot_assign_paths_and_errors():
    bot = make_bot()
    rotation = make_test_rotation()
    team = make_rotation_team(rotation_id=rotation.id, name="ch19", sort_order=1)
    slot = _make_slot(team_id=team.id, name="Main")
    target = MagicMock(spec=discord.Member)
    target.id = 222
    start_utc = datetime(2026, 12, 16, 14, 0, tzinfo=UTC)
    end_utc = start_utc + timedelta(hours=2)

    # 1. Stopped ephemeral seed edits original ephemeral embed with AllowedMentions.none().
    seeded_outcome = AssignRotationSlotOutcome(
        mode="seeded",
        rotation=rotation,
        team=team,
        slot=slot,
        target_user_id=222,
        seeded_duration_seconds=7200,
    )
    seed_ix = make_interaction()
    with (
        patch(
            "handlers.rotation.slots.assign_rotation_slot", new=AsyncMock(return_value=seeded_outcome)
        ) as mock_assign,
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_slot_assign(
            bot=bot,
            interaction=seed_ix,
            slot="Main",
            user=target,
            duration="2h",
            when=None,
            team="ch19",
        )
    assert mock_assign.await_args.kwargs["ctx"].bot is bot
    assert mock_assign.await_args.kwargs["actor"] is seed_ix.user
    assert mock_assign.await_args.kwargs["rotation"] == RotationRef.by_channel(555)
    assert mock_assign.await_args.kwargs["target"] is target
    assert mock_assign.await_args.kwargs["raw_duration"] == "2h"
    assert mock_assign.await_args.kwargs["team"] == "ch19"
    seed_kwargs = assert_allowed_mentions_none(seed_ix.edit_original_response)
    assert "Assigned <@222> to **Main**" in seed_kwargs["embed"].description

    # 2. running -> stopped race: public thinking placeholder is deleted and ephemeral followup embed is sent.
    race_ix = make_interaction(response_done=True)
    set_interaction_deferred_mode(interaction=race_ix, mode=DeferredNoticeMode.PUBLIC_THINKING)
    with (
        patch("handlers.rotation.slots.assign_rotation_slot", new=AsyncMock(return_value=seeded_outcome)),
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_slot_assign(bot=bot, interaction=race_ix, slot="Main", user=target)
    race_ix.delete_original_response.assert_awaited_once()
    assert race_ix.followup.send.await_args.kwargs["ephemeral"] is True
    assert "Assigned <@222> to **Main**" in race_ix.followup.send.await_args.kwargs["embed"].description

    # 3. Running immediate assignment (<= 15m) edits public response with target-only AllowedMentions.
    running_rot = make_test_rotation()
    imm_outcome = AssignRotationSlotOutcome(
        mode="assigned",
        rotation=running_rot,
        team=team,
        slot=slot,
        target_user_id=222,
        start_utc=start_utc,
        end_utc=end_utc,
        should_ping_target=True,
    )
    imm_ix = make_interaction(response_done=True)
    set_interaction_deferred_mode(interaction=imm_ix, mode=DeferredNoticeMode.PUBLIC_THINKING)
    with (
        patch("handlers.rotation.slots.assign_rotation_slot", new=AsyncMock(return_value=imm_outcome)),
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_slot_assign(bot=bot, interaction=imm_ix, slot="Main", user=target)
    imm_kwargs = imm_ix.edit_original_response.await_args.kwargs
    assert isinstance(imm_kwargs["view"], RotationSlotAssignedView)
    imm_kwargs["view"].stop()
    assert [u.id for u in imm_kwargs["allowed_mentions"].users] == [222]
    assert imm_kwargs["allowed_mentions"].roles is False
    assert imm_kwargs["allowed_mentions"].everyone is False

    # 4. Running future assignment (> 15m) posts publicly with AllowedMentions.none().
    fut_outcome = AssignRotationSlotOutcome(
        mode="assigned",
        rotation=running_rot,
        team=team,
        slot=slot,
        target_user_id=222,
        start_utc=start_utc + timedelta(hours=2),
        end_utc=end_utc + timedelta(hours=2),
        should_ping_target=False,
    )
    fut_ix = make_interaction(response_done=True)
    set_interaction_deferred_mode(interaction=fut_ix, mode=DeferredNoticeMode.PUBLIC_THINKING)
    with (
        patch("handlers.rotation.slots.assign_rotation_slot", new=AsyncMock(return_value=fut_outcome)),
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_slot_assign(bot=bot, interaction=fut_ix, slot="Main", user=target, when="in 2h")
    fut_kwargs = assert_allowed_mentions_none(fut_ix.edit_original_response)
    assert isinstance(fut_kwargs["view"], RotationSlotAssignedView)
    fut_kwargs["view"].stop()

    # 5. Cold-cache ephemeral defer on running assignment posts publicly via channel.send.
    cold_ix = make_interaction(response_done=True)
    cold_ix.channel.send = AsyncMock()
    set_interaction_deferred_mode(interaction=cold_ix, mode=DeferredNoticeMode.EPHEMERAL_THINKING)
    with (
        patch("handlers.rotation.slots.assign_rotation_slot", new=AsyncMock(return_value=imm_outcome)),
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_slot_assign(bot=bot, interaction=cold_ix, slot="Main", user=target)
    cold_send_kwargs = cold_ix.channel.send.await_args.kwargs
    assert isinstance(cold_send_kwargs["view"], RotationSlotAssignedView)
    cold_send_kwargs["view"].stop()
    assert [u.id for u in cold_send_kwargs["allowed_mentions"].users] == [222]
    assert cold_ix.edit_original_response.await_args.kwargs["content"] == "Slot assigned."

    # 6. AvailabilityError and RotationError.shift_overlap_conflict route cleanly as REJECTED.
    tz_ix = make_interaction(response_done=True)
    set_interaction_deferred_mode(interaction=tz_ix, mode=DeferredNoticeMode.PUBLIC_THINKING)
    with patch(
        "handlers.rotation.slots.assign_rotation_slot",
        new=AsyncMock(side_effect=AvailabilityError.timezone_required(action="slot_assign")),
    ):
        await handle_slash_rotation_slot_assign(bot=bot, interaction=tz_ix, slot="Main", user=target, when="in 2h")
    assert get_command_metric_outcome(target=tz_ix) is MetricOutcome.REJECTED
    tz_ix.delete_original_response.assert_awaited_once()
    tz_msg = tz_ix.followup.send.await_args.args[0]
    assert "/settings timezone" in tz_msg
    assert "specifying a `when` time" in tz_msg

    conflict_ix = make_interaction(response_done=True)
    set_interaction_deferred_mode(interaction=conflict_ix, mode=DeferredNoticeMode.PUBLIC_THINKING)
    conflict_err = RotationError.shift_overlap_conflict(
        user_id=222,
        conflict=OverlapConflictContext(
            conflict_alias="hene",
            conflict_team_name="ch19",
            conflict_slot_name="Support",
            conflict_start_utc=start_utc,
            conflict_end_utc=end_utc,
            is_same_rotation=True,
        ),
    )
    with patch("handlers.rotation.slots.assign_rotation_slot", new=AsyncMock(side_effect=conflict_err)):
        await handle_slash_rotation_slot_assign(bot=bot, interaction=conflict_ix, slot="Main", user=target)
    assert get_command_metric_outcome(target=conflict_ix) is MetricOutcome.REJECTED
    conflict_ix.delete_original_response.assert_awaited_once()
    assert "/rotation slot swap" in conflict_ix.followup.send.await_args.args[0]


async def test_handle_slash_rotation_slot_unassign_paths_and_errors():
    bot = make_bot()
    rotation = make_test_rotation()
    team = make_rotation_team(rotation_id=rotation.id, name="ch19", sort_order=1)
    slot = _make_slot(team_id=team.id, name="Main")
    start_utc = datetime(2026, 12, 16, 14, 0, tzinfo=UTC)
    end_utc = start_utc + timedelta(hours=2)

    # 1. Stopped seed clear edits original ephemeral embed.
    cleared_outcome = UnassignRotationSlotOutcome(
        mode="seed_cleared",
        rotation=rotation,
        team=team,
        slot=slot,
        cleared_seed=True,
        previous_seeded_user_id=222,
    )
    clear_ix = make_interaction()
    with (
        patch("handlers.rotation.slots.unassign_rotation_slot", new=AsyncMock(return_value=cleared_outcome)),
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_slot_unassign(bot=bot, interaction=clear_ix, slot="Main")
    clear_kwargs = assert_allowed_mentions_none(clear_ix.edit_original_response)
    assert "Unassigned <@222> from **Main**" in clear_kwargs["embed"].description

    # 2. running -> stopped race deletes public placeholder and replies ephemerally.
    race_ix = make_interaction(response_done=True)
    set_interaction_deferred_mode(interaction=race_ix, mode=DeferredNoticeMode.PUBLIC_THINKING)
    with (
        patch("handlers.rotation.slots.unassign_rotation_slot", new=AsyncMock(return_value=cleared_outcome)),
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_slot_unassign(bot=bot, interaction=race_ix, slot="Main")
    race_ix.delete_original_response.assert_awaited_once()
    assert race_ix.followup.send.await_args.kwargs["ephemeral"] is True

    # 3. Running unassign posts non-pinging public RotationSlotUnassignedView.
    running_rot = make_test_rotation()
    unassign_outcome = UnassignRotationSlotOutcome(
        mode="unassigned",
        rotation=running_rot,
        team=team,
        slot=slot,
        removed_user_id=222,
        vacated_start_utc=start_utc,
        vacated_end_utc=end_utc,
    )
    pub_ix = make_interaction(response_done=True)
    set_interaction_deferred_mode(interaction=pub_ix, mode=DeferredNoticeMode.PUBLIC_THINKING)
    with (
        patch("handlers.rotation.slots.unassign_rotation_slot", new=AsyncMock(return_value=unassign_outcome)),
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_slot_unassign(bot=bot, interaction=pub_ix, slot="Main")
    pub_kwargs = assert_allowed_mentions_none(pub_ix.edit_original_response)
    assert isinstance(pub_kwargs["view"], RotationSlotUnassignedView)
    pub_kwargs["view"].stop()

    # 4. Cold-cache ephemeral defer posts publicly via channel.send without pings.
    cold_ix = make_interaction(response_done=True)
    cold_ix.channel.send = AsyncMock()
    set_interaction_deferred_mode(interaction=cold_ix, mode=DeferredNoticeMode.EPHEMERAL_THINKING)
    with (
        patch("handlers.rotation.slots.unassign_rotation_slot", new=AsyncMock(return_value=unassign_outcome)),
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_slot_unassign(bot=bot, interaction=cold_ix, slot="Main")
    cold_send_kwargs = assert_allowed_mentions_none(cold_ix.channel.send)
    assert isinstance(cold_send_kwargs["view"], RotationSlotUnassignedView)
    cold_send_kwargs["view"].stop()
    assert cold_ix.edit_original_response.await_args.kwargs["content"] == "Slot unassigned."

    # 5. SLOT_ALREADY_OPEN error marks REJECTED and sends ephemeral followup.
    open_ix = make_interaction(response_done=True)
    set_interaction_deferred_mode(interaction=open_ix, mode=DeferredNoticeMode.PUBLIC_THINKING)
    with patch(
        "handlers.rotation.slots.unassign_rotation_slot",
        new=AsyncMock(
            side_effect=RotationError.slot_already_open(
                slot_name="Main",
                team_name="ch19",
                target_utc=start_utc,
            )
        ),
    ):
        await handle_slash_rotation_slot_unassign(bot=bot, interaction=open_ix, slot="Main")
    assert get_command_metric_outcome(target=open_ix) is MetricOutcome.REJECTED
    open_ix.delete_original_response.assert_awaited_once()
    assert "OPEN" in open_ix.followup.send.await_args.args[0]


async def test_handle_slash_rotation_slot_swap_paths_and_errors():
    bot = make_bot()
    running_rot = make_test_rotation()
    team = make_rotation_team(rotation_id=running_rot.id, name="ch19", sort_order=1)
    slot_a = _make_slot(team_id=team.id, name="Main", sort_order=1)
    slot_b = _make_slot(team_id=team.id, name="Support", sort_order=2)
    now = datetime(2026, 12, 16, 14, 0, tzinfo=UTC)

    # 1. Two-holder swap posts public RotationSlotsSwappedView pinging only active holders, never displaced users.
    swap_outcome = SwapRotationSlotsOutcome(
        rotation=running_rot,
        team_a=team,
        slot_a=slot_a,
        team_b=team,
        slot_b=slot_b,
        swapped_at=now,
        moved_from_a_user_id=222,
        moved_from_a_end_utc=now + timedelta(hours=2),
        moved_from_b_user_id=333,
        moved_from_b_end_utc=now + timedelta(hours=3),
        mention_user_ids=(222, 333),
        displaced_shifts=(
            DisplacedShiftSummary(
                team_name="ch19",
                slot_name="Support",
                user_id=999,
                start_utc=now + timedelta(hours=1),
                end_utc=now + timedelta(hours=2),
            ),
        ),
    )
    swap_ix = make_interaction(response_done=True)
    set_interaction_deferred_mode(interaction=swap_ix, mode=DeferredNoticeMode.PUBLIC_THINKING)
    with (
        patch("handlers.rotation.slots.swap_rotation_slots", new=AsyncMock(return_value=swap_outcome)),
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_slot_swap(bot=bot, interaction=swap_ix, slot_a="Main", slot_b="Support")
    swap_kwargs = swap_ix.edit_original_response.await_args.kwargs
    assert isinstance(swap_kwargs["view"], RotationSlotsSwappedView)
    swap_kwargs["view"].stop()
    assert [u.id for u in swap_kwargs["allowed_mentions"].users] == [222, 333]
    assert swap_kwargs["allowed_mentions"].roles is False
    assert swap_kwargs["allowed_mentions"].everyone is False
    assert 999 not in [u.id for u in swap_kwargs["allowed_mentions"].users]

    # 2. Cold-cache ephemeral defer on single-holder move posts publicly and resolves with "Slot moved.".
    move_outcome = SwapRotationSlotsOutcome(
        rotation=running_rot,
        team_a=team,
        slot_a=slot_a,
        team_b=team,
        slot_b=slot_b,
        swapped_at=now,
        moved_from_a_user_id=222,
        moved_from_a_end_utc=now + timedelta(hours=2),
        moved_from_b_user_id=None,
        moved_from_b_end_utc=None,
        mention_user_ids=(222,),
    )
    cold_ix = make_interaction(response_done=True)
    cold_ix.channel.send = AsyncMock()
    set_interaction_deferred_mode(interaction=cold_ix, mode=DeferredNoticeMode.EPHEMERAL_THINKING)
    with (
        patch("handlers.rotation.slots.swap_rotation_slots", new=AsyncMock(return_value=move_outcome)),
        patch("handlers.rotation.common.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_slot_swap(bot=bot, interaction=cold_ix, slot_a="Main", slot_b="Support")
    cold_send_kwargs = cold_ix.channel.send.await_args.kwargs
    assert isinstance(cold_send_kwargs["view"], RotationSlotsSwappedView)
    cold_send_kwargs["view"].stop()
    assert [u.id for u in cold_send_kwargs["allowed_mentions"].users] == [222]
    assert cold_ix.edit_original_response.await_args.kwargs["content"] == "Slot moved."

    # 3. Stopped rejection under warm-cache ephemeral defer edits placeholder directly without deleting.
    stopped_eph_ix = make_interaction(response_done=True)
    set_interaction_deferred_mode(interaction=stopped_eph_ix, mode=DeferredNoticeMode.EPHEMERAL_THINKING)
    with patch(
        "handlers.rotation.slots.swap_rotation_slots",
        new=AsyncMock(side_effect=RotationError.swap_requires_running(alias="hene")),
    ):
        await handle_slash_rotation_slot_swap(bot=bot, interaction=stopped_eph_ix, slot_a="Main", slot_b="Support")
    assert get_command_metric_outcome(target=stopped_eph_ix) is MetricOutcome.REJECTED
    stopped_eph_ix.delete_original_response.assert_not_awaited()
    stopped_eph_ix.followup.send.assert_not_awaited()
    assert "/rotation start" in stopped_eph_ix.edit_original_response.await_args.kwargs["content"]

    # 4. Stopped rejection after a public defer race deletes public thinking placeholder and sends ephemeral followup.
    stopped_ix = make_interaction(response_done=True)
    set_interaction_deferred_mode(interaction=stopped_ix, mode=DeferredNoticeMode.PUBLIC_THINKING)
    with patch(
        "handlers.rotation.slots.swap_rotation_slots",
        new=AsyncMock(side_effect=RotationError.swap_requires_running(alias="hene")),
    ):
        await handle_slash_rotation_slot_swap(bot=bot, interaction=stopped_ix, slot_a="Main", slot_b="Support")
    assert get_command_metric_outcome(target=stopped_ix) is MetricOutcome.REJECTED
    stopped_ix.delete_original_response.assert_awaited_once()
    assert "/rotation start" in stopped_ix.followup.send.await_args.args[0]
