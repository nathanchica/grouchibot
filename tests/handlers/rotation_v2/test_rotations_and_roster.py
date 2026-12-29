"""Unit tests for `handlers.rotation_v2.rotations` and `handlers.rotation_v2.roster`."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from data.rotation_v2.constants import RotationStatus
from data.rotation_v2.types import RotationListPage
from handlers.rotation_v2 import roster as roster_mod
from handlers.rotation_v2 import rotations as rotations_mod
from handlers.rotation_v2.roster import (
    handle_slash_rotation_demote,
    handle_slash_rotation_join,
    handle_slash_rotation_leave,
    handle_slash_rotation_member_add,
    handle_slash_rotation_member_remove,
    handle_slash_rotation_promote,
)
from handlers.rotation_v2.rotations import (
    handle_slash_rotation_availability,
    handle_slash_rotation_channel,
    handle_slash_rotation_create,
    handle_slash_rotation_delete,
    handle_slash_rotation_edit,
    handle_slash_rotation_list,
    handle_slash_rotation_view,
)
from services.rotation_v2.common import RotationActor
from services.rotation_v2.constants import RotationMemberRemoveReason
from services.rotation_v2.effects import EffectDispatchResult
from services.rotation_v2.leaders import DemoteLeadersResult, PromoteLeadersResult
from services.rotation_v2.members import AddMembersResult, JoinRotationResult, RemoveMemberResult
from services.rotation_v2.queries import RotationAvailabilityResult
from services.rotation_v2.rotations import (
    CreateRotationResult,
    MoveRotationChannelResult,
    RotationDeleteContext,
    RotationEditContext,
)
from tests.handlers.rotation_v2.helpers import (
    NOW,
    make_binding,
    make_interaction,
    make_rotation,
    make_summary,
    make_team,
)
from views.rotation_v2.modals import AddRotationMembersModal, CreateRotationModal


async def test_rotation_crud_and_discovery_handlers() -> None:
    bot = MagicMock()
    rot = make_rotation(status=RotationStatus.RUNNING)
    summary = make_summary(rotation=rot)
    interaction = make_interaction(channel_id=rot.channel_id)
    runtime = MagicMock()
    runtime.dispatcher = MagicMock()
    runtime.delivery = MagicMock(handle_channel_moved=AsyncMock(), delete_channel_messages=AsyncMock())

    # create -> opens CreateRotationModal without deferring
    with patch.object(rotations_mod, "validate_rotation_create_precheck", return_value=rot.channel_id):
        await handle_slash_rotation_create(bot=bot, interaction=interaction, runtime=runtime)
    sent_modal = interaction.response.send_modal.await_args.args[0]
    assert isinstance(sent_modal, CreateRotationModal)
    interaction.response.defer.assert_not_awaited()

    # Invoking _on_created passes known_role_id to RotationInfoView and sends role warnings when present.
    rot_with_role = replace(rot, role_id=777)
    summary_with_role = make_summary(rotation=rot_with_role)
    created_res = CreateRotationResult(
        rotation=rot_with_role,
        default_team=make_team(rotation_id=rot_with_role.id),
        leader_ids=(10,),
        effect_result=EffectDispatchResult(),
    )
    submit_ix = make_interaction(channel_id=rot.channel_id)
    submit_ix.response.is_done.return_value = False
    sent_modal.last_role_warnings = ("role_create_failed",)
    with (
        patch.object(rotations_mod, "get_rotation_view", new=AsyncMock(return_value=summary_with_role)),
        patch.object(rotations_mod, "resolve_display_names", new=AsyncMock(return_value={})),
        patch.object(rotations_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(rotations_mod, "RotationInfoView") as info_view_cls,
        patch.object(rotations_mod, "format_rotation_role_warnings", return_value="Role warning"),
        patch.object(rotations_mod, "send_ephemeral_notice", new=AsyncMock()) as warn_notice,
    ):
        fake_view = MagicMock()
        info_view_cls.return_value = fake_view
        assert sent_modal.on_success is not None
        await sent_modal.on_success(submit_ix, created_res)
    assert info_view_cls.call_args is not None
    assert info_view_cls.call_args.kwargs["known_role_id"] == 777
    submit_ix.response.send_message.assert_awaited_once()
    warn_notice.assert_awaited_once_with(interaction=submit_ix, message="Role warning")

    # list -> edits original ephemeral view
    list_page = RotationListPage(entries=(), page=0, page_size=10, total_count=0, total_pages=1)
    list_ix = make_interaction()
    with (
        patch.object(rotations_mod, "list_rotations", new=AsyncMock(return_value=list_page)),
        patch.object(rotations_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
    ):
        await handle_slash_rotation_list(interaction=list_ix)
    list_ix.edit_original_response.assert_awaited_once()

    # view -> ephemeral or public
    view_ix = make_interaction()
    with (
        patch.object(rotations_mod, "get_rotation_view", new=AsyncMock(return_value=summary)),
        patch.object(rotations_mod, "resolve_display_names", new=AsyncMock(return_value={})),
        patch.object(rotations_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
    ):
        await handle_slash_rotation_view(bot=bot, interaction=view_ix, public=False, runtime=runtime)
    view_ix.edit_original_response.assert_awaited_once()

    # availability -> renders RotationAvailabilityView
    avail_res = RotationAvailabilityResult(
        rotation=rot,
        target_utc=NOW,
        is_now=True,
        requester_timezone="UTC",
        lookahead_days=7,
        total_member_count=0,
        entries=(),
    )
    avail_ix = make_interaction()
    with (
        patch.object(rotations_mod, "get_rotation_availability", new=AsyncMock(return_value=avail_res)),
        patch.object(rotations_mod, "resolve_display_names", new=AsyncMock(return_value={})),
        patch.object(rotations_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
    ):
        await handle_slash_rotation_availability(bot=bot, interaction=avail_ix)
    avail_ix.edit_original_response.assert_awaited_once()

    # edit -> opens RotationEditLauncherView
    edit_ix = make_interaction()
    with (
        patch.object(rotations_mod, "resolve_rotation_actor", new=AsyncMock(return_value=RotationActor(user_id=10))),
        patch.object(
            rotations_mod, "prepare_rotation_edit", new=AsyncMock(return_value=RotationEditContext(rotation=rot))
        ),
        patch.object(rotations_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
    ):
        await handle_slash_rotation_edit(interaction=edit_ix, runtime=runtime)
    edit_ix.edit_original_response.assert_awaited_once()

    # channel move -> calls delivery.handle_channel_moved when changed
    moved_rot = replace(rot, channel_id=299)
    move_res = MoveRotationChannelResult(
        previous=rot,
        rotation=moved_rot,
        previous_channel_id=rot.channel_id,
        changed=True,
        effect_result=EffectDispatchResult(),
    )
    ch_ix = make_interaction()
    with (
        patch.object(
            rotations_mod,
            "resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=10, is_server_admin=True)),
        ),
        patch.object(rotations_mod, "validate_or_resolve_rotation_channel", new=AsyncMock(return_value=299)),
        patch.object(rotations_mod, "move_rotation_channel", new=AsyncMock(return_value=move_res)),
        patch.object(rotations_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
    ):
        await handle_slash_rotation_channel(
            bot=bot, interaction=ch_ix, channel=SimpleNamespace(id=299), runtime=runtime
        )
    runtime.delivery.handle_channel_moved.assert_awaited_once_with(result=move_res)

    # channel move -> non-admin is rejected before probing target channel via REST.
    denied_ch_ix = make_interaction()
    resolve_channel_mock = AsyncMock(return_value=299)
    with (
        patch.object(
            rotations_mod,
            "resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=10, is_server_admin=False)),
        ),
        patch.object(rotations_mod, "validate_or_resolve_rotation_channel", new=resolve_channel_mock),
    ):
        await handle_slash_rotation_channel(
            bot=bot, interaction=denied_ch_ix, channel=SimpleNamespace(id=299), runtime=runtime
        )
    resolve_channel_mock.assert_not_awaited()

    # delete -> renders RotationDeleteConfirmView
    del_ix = make_interaction()
    with (
        patch.object(rotations_mod, "resolve_rotation_actor", new=AsyncMock(return_value=RotationActor(user_id=10))),
        patch.object(
            rotations_mod, "prepare_rotation_delete", new=AsyncMock(return_value=RotationDeleteContext(summary=summary))
        ),
        patch.object(rotations_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
    ):
        await handle_slash_rotation_delete(bot=bot, interaction=del_ix, runtime=runtime)
    del_ix.edit_original_response.assert_awaited_once()


async def test_roster_and_leader_handlers() -> None:
    bot = MagicMock()
    rot = make_rotation()
    runtime = MagicMock()
    runtime.dispatcher = MagicMock()
    runtime.delivery = MagicMock(handle_member_removed_cleanup=AsyncMock())

    # member add without user -> opens AddRotationMembersModal directly
    modal_ix = make_interaction(channel_id=rot.channel_id)
    with patch.object(
        roster_mod,
        "validate_rotation_bound_channel_precheck",
        return_value=make_binding(rotation=rot),
    ):
        await handle_slash_rotation_member_add(bot=bot, interaction=modal_ix, user=None, runtime=runtime)
    assert isinstance(modal_ix.response.send_modal.await_args.args[0], AddRotationMembersModal)

    target_member = MagicMock(spec=discord.Member)
    target_member.id = 55
    target_member.bot = False
    target_member.system = False
    target_member.roles = []
    target_member.guild = SimpleNamespace(id=100)

    remove_res = RemoveMemberResult(
        rotation=rot,
        removed_user_id=10,
        reason=RotationMemberRemoveReason.LEFT,
        self_removed=True,
        removed_from_roster=True,
        removed_priority_slot_ids=(),
        cleared_seed_slot_ids=(),
        vacated_blocks=(),
        closed_sessions=(),
        cancelled_checkin_ids=(),
        cancelled_checkin_message_ids=(),
        cancelled_fill_ids=(),
        cancelled_fill_message_ids=(),
    )
    join_res = JoinRotationResult(rotation=rot, user_id=10, primary_character_name="Hero")
    add_res = AddMembersResult(
        rotation=rot,
        added_user_ids=(55,),
        already_member_user_ids=(),
        ineligible_members=(),
        active_character_names={55: "Buddy"},
    )
    promote_res = PromoteLeadersResult(
        rotation=rot,
        promoted_user_ids=(55,),
        skipped_leader_ids=(),
        leader_ids=(1, 55),
    )
    demote_res = DemoteLeadersResult(
        rotation=rot,
        demoted_user_ids=(55,),
        skipped_non_leader_ids=(),
        remaining_leader_ids=(1,),
        became_leaderless=False,
    )

    with (
        patch(
            "handlers.rotation_v2.common.resolve_rotation_actor", new=AsyncMock(return_value=RotationActor(user_id=10))
        ),
        patch("handlers.rotation_v2.common.resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(roster_mod, "join_rotation", new=AsyncMock(return_value=join_res)),
        patch.object(roster_mod, "leave_rotation", new=AsyncMock(return_value=remove_res)),
        patch.object(roster_mod, "add_members", new=AsyncMock(return_value=add_res)),
        patch.object(
            roster_mod,
            "remove_member",
            new=AsyncMock(return_value=replace(remove_res, removed_user_id=55, self_removed=False)),
        ),
        patch.object(roster_mod, "promote_leaders", new=AsyncMock(return_value=promote_res)),
        patch.object(roster_mod, "demote_leaders", new=AsyncMock(return_value=demote_res)),
        patch.object(roster_mod, "assign_rotation_role_for_users", new=AsyncMock(return_value=())) as assign_role,
        patch.object(roster_mod, "unassign_rotation_role_for_users", new=AsyncMock(return_value=())) as unassign_role,
    ):
        await handle_slash_rotation_join(bot=bot, interaction=make_interaction(), runtime=runtime)
        await handle_slash_rotation_leave(bot=bot, interaction=make_interaction(), runtime=runtime)
        await handle_slash_rotation_member_add(
            bot=bot, interaction=make_interaction(), user=target_member, runtime=runtime
        )
        await handle_slash_rotation_member_remove(
            bot=bot, interaction=make_interaction(), user=target_member, runtime=runtime
        )
        await handle_slash_rotation_promote(interaction=make_interaction(), user=target_member)
        await handle_slash_rotation_demote(interaction=make_interaction(), user=target_member)

    assert assign_role.await_count == 2
    assert unassign_role.await_count == 2
    assert runtime.delivery.handle_member_removed_cleanup.await_count == 2
