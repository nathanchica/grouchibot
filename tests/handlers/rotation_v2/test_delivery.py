"""Unit tests for `handlers.rotation_v2.delivery`."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from data.rotation_v2.constants import (
    RotationCheckinStatus,
    RotationFillStatus,
    RotationWakeKind,
)
from data.rotation_v2.types import NextWakeDescriptor
from handlers.rotation_v2 import delivery as delivery_mod
from handlers.rotation_v2.delivery import RotationDiscordDelivery
from handlers.rotation_v2.delivery_helpers import ChannelUnreachableCallback
from services.rotation_v2.checkins import (
    DeclineCheckinResult,
    ExpireDueCheckinsResult,
    OpenedCheckin,
    ProcessDueCheckinsResult,
)
from services.rotation_v2.claims import ClaimSlotResult
from services.rotation_v2.constants import RotationMemberRemoveReason, RotationStopReason
from services.rotation_v2.cover import DropCoverResult, KeepCoverResult
from services.rotation_v2.errors import RotationV2ServiceError
from services.rotation_v2.fill_lifecycle import AdvancedFillPing, AdvanceFillPingsResult, ExpireFillsResult
from services.rotation_v2.hooks.types import RotationHookReconcileSummary
from services.rotation_v2.members import RemoveMemberResult
from services.rotation_v2.playtime import PlaytimeBoundaryResult
from services.rotation_v2.rotations import MoveRotationChannelResult
from services.rotation_v2.scheduler.types import RotationStartupRecoveryResult, RotationWakeDispatchResult
from services.rotation_v2.vacate import VacateBlocksResult
from tests.handlers.rotation_v2.helpers import (
    NOW,
    make_channel,
    make_checkin,
    make_fill,
    make_http_exception,
    make_interaction,
    make_opened_fill,
    make_rotation,
    make_slot,
    make_team,
)


def _delivery_for_channels(
    channels_by_id: dict[int, MagicMock],
    *,
    on_channel_unreachable: ChannelUnreachableCallback | None = None,
) -> RotationDiscordDelivery:
    bot = MagicMock(spec=discord.Client)
    guild = MagicMock(spec=discord.Guild)
    guild.id = 100
    guild.get_channel = MagicMock(side_effect=lambda cid: channels_by_id.get(cid))
    guild.get_channel_or_thread = MagicMock(side_effect=lambda cid: channels_by_id.get(cid))
    bot.get_guild = MagicMock(return_value=guild)
    bot.get_channel = MagicMock(side_effect=lambda cid: channels_by_id.get(cid))
    return RotationDiscordDelivery(bot=bot, on_channel_unreachable=on_channel_unreachable)


async def test_deliver_opened_checkins_and_fills_delete_orphans_on_stale_persist() -> None:
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)
    channel = make_channel(channel_id=rot.channel_id)
    channel.send.side_effect = [MagicMock(id=801), MagicMock(id=802)]
    delivery = _delivery_for_channels({rot.channel_id: channel})

    checkin = make_checkin(rotation_id=rot.id, slot_id=slot.id, message_id=None)
    opened_ci = OpenedCheckin(checkin=checkin, slot=slot, team_name=team.name)
    resolved_ci = replace(checkin, status=RotationCheckinStatus.CONFIRMED, message_id=None)

    opened_fill = make_opened_fill(rotation=rot, slot=slot, team_name=team.name)
    closed_fill = replace(opened_fill.fill_request, status=RotationFillStatus.FILLED, prompt_message_id=None)

    with (
        patch.object(delivery_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(delivery_mod, "set_checkin_message_id", new=AsyncMock(return_value=resolved_ci)),
        patch.object(delivery_mod, "set_fill_prompt_message_id", new=AsyncMock(return_value=closed_fill)),
    ):
        await delivery.deliver_opened_checkins(rotation=rot, opened_checkins=(opened_ci,), has_multiple_teams=False)
        await delivery.deliver_opened_fills(rotation=rot, opened_fills=(opened_fill,), has_multiple_teams=False)

    channel.partial_msgs[801].delete.assert_awaited_once()
    channel.partial_msgs[802].delete.assert_awaited_once()


async def test_deliver_advanced_fill_pings_deletes_previous_prompt() -> None:
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)
    channel = make_channel(channel_id=rot.channel_id)
    channel.send = AsyncMock(return_value=MagicMock(id=910))
    delivery = _delivery_for_channels({rot.channel_id: channel})

    fill = make_fill(rotation_id=rot.id, slot_id=slot.id, prompt_message_id=900)
    ping = AdvancedFillPing(
        fill_request=fill,
        slot=slot,
        team_name=team.name,
        ping_user_ids=(22, 23),
        previous_prompt_message_id=900,
        remaining_candidate_count=0,
        has_more_candidates=False,
    )
    persisted = replace(fill, prompt_message_id=910)

    with (
        patch.object(delivery_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(delivery_mod, "set_fill_prompt_message_id", new=AsyncMock(return_value=persisted)),
    ):
        await delivery.deliver_advanced_fill_pings(rotation=rot, advanced_pings=(ping,), has_multiple_teams=False)

    channel.send.assert_awaited_once()
    channel.partial_msgs[900].delete.assert_awaited_once()


async def test_handle_wake_dispatch_and_startup_recovery() -> None:
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)
    channel = make_channel(channel_id=rot.channel_id)
    delivery = _delivery_for_channels({rot.channel_id: channel})

    expired_ci = make_checkin(
        rotation_id=rot.id,
        slot_id=slot.id,
        message_id=401,
        status=RotationCheckinStatus.EXPIRED,
    )
    expired_fill = make_fill(
        rotation_id=rot.id,
        slot_id=slot.id,
        prompt_message_id=402,
        status=RotationFillStatus.EXPIRED,
    )
    wake_ci = NextWakeDescriptor(
        wake_kind=RotationWakeKind.CHECKIN_DEADLINE,
        wake_at_utc=NOW,
        rotation_id=rot.id,
        target_id=expired_ci.id,
    )
    result = RotationWakeDispatchResult(
        wake=wake_ci,
        dispatched_at_utc=NOW,
        server_id=rot.server_id,
        rotation_ids=(rot.id,),
        playtime_results=(PlaytimeBoundaryResult(rotation=rot, resolved_checkin_message_ids=(400,)),),
        checkin_process_result=ProcessDueCheckinsResult(rotation=rot),
        checkin_expire_result=ExpireDueCheckinsResult(rotation=rot, expired_checkins=(expired_ci,)),
        fill_ping_result=AdvanceFillPingsResult(rotation=rot),
        fill_expire_result=ExpireFillsResult(rotation=rot, expired_fills=(expired_fill,)),
    )

    with (
        patch.object(delivery_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(
            delivery,
            "_resolve_structure_meta",
            new=AsyncMock(return_value=(False, {slot.id: (team.name, slot)})),
        ),
    ):
        await delivery.handle_wake_dispatch_result(result)
        await delivery.handle_startup_recovery_result(
            RotationStartupRecoveryResult(
                recovered_at_utc=NOW,
                playtime_results=(PlaytimeBoundaryResult(rotation=rot, resolved_checkin_message_ids=(403,)),),
            )
        )

    channel.partial_msgs[400].delete.assert_awaited_once()
    channel.partial_msgs[401].edit.assert_awaited_once()
    channel.partial_msgs[402].edit.assert_awaited_once()
    channel.partial_msgs[403].delete.assert_awaited_once()


async def test_handle_hook_summary_and_channel_moved_suppress_mentions() -> None:
    rot = make_rotation(channel_id=201, role_id=300)
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)
    old_ch = make_channel(channel_id=200)
    new_ch = make_channel(channel_id=201)
    delivery = _delivery_for_channels({200: old_ch, 201: new_ch})

    eviction = RemoveMemberResult(
        rotation=rot,
        removed_user_id=50,
        reason=RotationMemberRemoveReason.RESTRICTED,
        self_removed=False,
        removed_from_roster=True,
        removed_priority_slot_ids=(),
        cleared_seed_slot_ids=(),
        vacated_blocks=(),
        closed_sessions=(),
        cancelled_checkin_ids=(),
        cancelled_checkin_message_ids=(301,),
        cancelled_fill_ids=(),
        cancelled_fill_message_ids=(),
    )
    opened_fill = make_opened_fill(rotation=rot, slot=slot, team_name=team.name)
    summary = RotationHookReconcileSummary(evictions=(eviction,), opened_fills=(opened_fill,))

    guild_left_eviction = replace(eviction, removed_user_id=51, reason=RotationMemberRemoveReason.GUILD_LEFT)
    unassign_mock = AsyncMock(return_value=())
    new_ch.send.side_effect = [MagicMock(id=950), MagicMock(id=951), MagicMock(id=952)]

    repost_ci = make_checkin(rotation_id=rot.id, slot_id=slot.id, message_id=None)
    repost_fill = make_fill(rotation_id=rot.id, slot_id=slot.id, prompt_message_id=None)
    move_res = MoveRotationChannelResult(
        previous=replace(rot, channel_id=200),
        rotation=rot,
        previous_channel_id=200,
        changed=True,
        effect_result=SimpleNamespace(),  # type: ignore[arg-type]
        cleared_fill_message_ids=(111,),
        cleared_checkin_message_ids=(112,),
        repost_fills=(repost_fill,),
        repost_checkins=(repost_ci,),
    )

    with (
        patch.object(delivery_mod, "unassign_rotation_role_for_users", new=unassign_mock),
        patch.object(delivery_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(
            delivery_mod,
            "set_fill_prompt_message_id",
            new=AsyncMock(return_value=replace(opened_fill.fill_request, prompt_message_id=950)),
        ),
        patch.object(
            delivery_mod, "set_checkin_message_id", new=AsyncMock(return_value=replace(repost_ci, message_id=951))
        ),
        patch.object(
            delivery,
            "_resolve_structure_meta",
            new=AsyncMock(return_value=(False, {slot.id: (team.name, slot)})),
        ),
    ):
        await delivery.handle_hook_reconcile_summary(
            RotationHookReconcileSummary(evictions=(eviction, guild_left_eviction), opened_fills=summary.opened_fills)
        )
        # Only RESTRICTED (still in server) triggers role unassign, not GUILD_LEFT.
        unassign_mock.assert_awaited_once()
        assert unassign_mock.await_args is not None
        assert unassign_mock.await_args.kwargs["user_ids"] == [50]

        await delivery.handle_channel_moved(result=move_res)

    old_ch.partial_msgs[111].delete.assert_awaited_once()
    old_ch.partial_msgs[112].delete.assert_awaited_once()
    # Channel-move reposts never re-ping.
    for call in new_ch.send.await_args_list[1:]:
        assert call.kwargs["allowed_mentions"].users is False


async def test_button_callbacks_avoid_double_delivery_and_respect_exclusions() -> None:
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)
    channel = make_channel(channel_id=rot.channel_id)
    delivery = _delivery_for_channels({rot.channel_id: channel})
    interaction = make_interaction(channel=channel)
    interaction.message = MagicMock(id=500)

    remainder_fill = make_opened_fill(rotation=rot, slot=slot, team_name=team.name)
    vacate = VacateBlocksResult(
        rotation=rot,
        vacated_blocks=(),
        closed_sessions=(),
        cancelled_checkin_ids=(),
        cancelled_checkin_message_ids=(500, 501),
        cancelled_fill_ids=(),
        cancelled_fill_message_ids=(502,),
        opened_fills=(remainder_fill,),
    )
    claim_res = ClaimSlotResult(
        rotation=rot,
        slot=slot,
        team_name=team.name,
        claimer_user_id=10,
        claim_start_utc=NOW,
        claim_end_utc=NOW,
        block_count=1,
        was_needs_cover=True,
        outgoing_holder_user_id=20,
        starts_new_stint=False,
        written_blocks=(),
        closed_fill_message_ids=(502,),
        cancelled_checkin_message_ids=(501,),
        remainder_vacate_result=vacate,
        opened_remainder_fills=(remainder_fill,),
    )

    with (
        patch.object(delivery_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(delivery_mod, "resolve_has_multiple_teams", new=AsyncMock(return_value=False)) as count_mock,
        patch.object(delivery, "deliver_opened_fills", new=AsyncMock()) as deliver_fills_mock,
    ):
        await delivery.handle_checkin_declined(
            interaction,
            DeclineCheckinResult(
                rotation=rot,
                checkin=make_checkin(rotation_id=rot.id, slot_id=slot.id),
                slot=slot,
                team_name=team.name,
                vacate_result=vacate,
            ),
        )
        # Source interaction message 500 is NOT deleted.
        assert 500 not in channel.partial_msgs
        channel.partial_msgs[501].delete.assert_awaited_once()
        channel.partial_msgs[502].delete.assert_awaited_once()

        await delivery.handle_cover_kept(
            interaction,
            KeepCoverResult(
                rotation=rot,
                fill_request=make_fill(rotation_id=rot.id, slot_id=slot.id, holder_user_id=10),
                slot=slot,
                team_name=team.name,
                restored_blocks=(),
                cancelled_fill_message_id=500,
            ),
        )
        assert 500 not in channel.partial_msgs

        count_mock.reset_mock()
        deliver_fills_mock.reset_mock()
        await delivery.handle_cover_dropped(
            interaction,
            DropCoverResult(
                rotation=rot,
                fill_request=make_fill(rotation_id=rot.id, slot_id=slot.id, holder_user_id=10),
                slot=slot,
                team_name=team.name,
                vacate_result=vacate,
                cancelled_fill_message_id=502,
            ),
        )
        channel.partial_msgs[502].edit.assert_awaited_once()
        # Multi-team count is computed once and forwarded to deliver_opened_fills.
        count_mock.assert_awaited_once()
        assert deliver_fills_mock.await_args is not None
        assert deliver_fills_mock.await_args.kwargs["has_multiple_teams"] is False

        deliver_fills_mock.reset_mock()
        remainder_vacate = VacateBlocksResult(
            rotation=rot,
            vacated_blocks=(),
            closed_sessions=(),
            cancelled_checkin_ids=(),
            cancelled_checkin_message_ids=(503,),
            cancelled_fill_ids=(),
            cancelled_fill_message_ids=(504,),
            opened_fills=(remainder_fill,),
        )
        claim_res_with_vacate = replace(claim_res, remainder_vacate_result=remainder_vacate)
        await delivery.handle_slot_claimed(interaction, claim_res_with_vacate)
        channel.partial_msgs[503].delete.assert_awaited_once()
        channel.partial_msgs[504].delete.assert_awaited_once()
        # Only one deliver_opened_fills call with opened_remainder_fills.
        deliver_fills_mock.assert_awaited_once_with(
            rotation=rot,
            opened_fills=(remainder_fill,),
            has_multiple_teams=False,
        )


async def test_concurrent_deletion_during_send_cleans_orphan_and_continues() -> None:
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)
    channel = make_channel(channel_id=rot.channel_id)
    channel.send.side_effect = [MagicMock(id=811), MagicMock(id=812), MagicMock(id=813), MagicMock(id=814)]
    delivery = _delivery_for_channels({rot.channel_id: channel})

    ci1 = OpenedCheckin(
        checkin=make_checkin(rotation_id=rot.id, slot_id=slot.id, message_id=None),
        slot=slot,
        team_name=team.name,
    )
    ci2 = OpenedCheckin(
        checkin=make_checkin(rotation_id=rot.id, slot_id=slot.id, message_id=None),
        slot=slot,
        team_name=team.name,
    )
    f1 = make_opened_fill(rotation=rot, slot=slot, team_name=team.name)
    f2 = make_opened_fill(rotation=rot, slot=slot, team_name=team.name)

    with (
        patch.object(delivery_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(
            delivery_mod,
            "set_checkin_message_id",
            new=AsyncMock(
                side_effect=[
                    RotationV2ServiceError.checkin_not_found(checkin_id=ci1.checkin.id),
                    replace(ci2.checkin, message_id=812),
                ]
            ),
        ),
        patch.object(
            delivery_mod,
            "set_fill_prompt_message_id",
            new=AsyncMock(
                side_effect=[
                    RotationV2ServiceError.fill_request_not_found(fill_request_id=f1.fill_request.id),
                    replace(f2.fill_request, prompt_message_id=814),
                ]
            ),
        ),
    ):
        await delivery.deliver_opened_checkins(rotation=rot, opened_checkins=(ci1, ci2), has_multiple_teams=False)
        await delivery.deliver_opened_fills(rotation=rot, opened_fills=(f1, f2), has_multiple_teams=False)

    channel.partial_msgs[811].delete.assert_awaited_once()
    assert 812 not in channel.partial_msgs
    channel.partial_msgs[813].delete.assert_awaited_once()
    assert 814 not in channel.partial_msgs


async def test_load_rotation_by_id_only_uses_primary_key_lookup() -> None:
    rot = make_rotation()
    bot = MagicMock(spec=discord.Client)
    uow = MagicMock()
    uow.rotations = SimpleNamespace(
        get=AsyncMock(return_value=rot),
        list_running=AsyncMock(side_effect=AssertionError("should not scan list_running")),
    )
    uow.__aenter__ = AsyncMock(return_value=uow)
    uow.__aexit__ = AsyncMock(return_value=None)
    delivery = RotationDiscordDelivery(bot=bot, uow_factory=lambda: uow)

    found = await delivery._load_rotation_by_id_only(rotation_id=rot.id)
    assert found == rot
    uow.rotations.get.assert_awaited_once()
    assert uow.rotations.get.await_args is not None
    assert uow.rotations.get.await_args.args[0].rotation_id == rot.id


async def test_transient_persist_failure_keeps_live_message_and_continues_batch() -> None:
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)
    channel = make_channel(channel_id=rot.channel_id)
    channel.send.side_effect = [MagicMock(id=901), MagicMock(id=902), MagicMock(id=903), MagicMock(id=904)]
    delivery = _delivery_for_channels({rot.channel_id: channel})

    ci1 = OpenedCheckin(
        checkin=make_checkin(rotation_id=rot.id, slot_id=slot.id, message_id=None),
        slot=slot,
        team_name=team.name,
    )
    ci2 = OpenedCheckin(
        checkin=make_checkin(rotation_id=rot.id, slot_id=slot.id, message_id=None),
        slot=slot,
        team_name=team.name,
    )
    f1 = make_opened_fill(rotation=rot, slot=slot, team_name=team.name)
    f2 = make_opened_fill(rotation=rot, slot=slot, team_name=team.name)

    with (
        patch.object(delivery_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(
            delivery_mod,
            "set_checkin_message_id",
            new=AsyncMock(side_effect=[RuntimeError("transient db blip"), replace(ci2.checkin, message_id=902)]),
        ),
        patch.object(
            delivery_mod,
            "set_fill_prompt_message_id",
            new=AsyncMock(
                side_effect=[RuntimeError("transient db blip"), replace(f2.fill_request, prompt_message_id=904)]
            ),
        ),
    ):
        await delivery.deliver_opened_checkins(rotation=rot, opened_checkins=(ci1, ci2), has_multiple_teams=False)
        await delivery.deliver_opened_fills(rotation=rot, opened_fills=(f1, f2), has_multiple_teams=False)

    assert channel.send.await_count == 4
    assert 901 not in channel.partial_msgs
    assert 902 not in channel.partial_msgs
    assert 903 not in channel.partial_msgs
    assert 904 not in channel.partial_msgs


async def test_expired_prompt_edit_failure_falls_back_to_delete() -> None:
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)
    channel = make_channel(channel_id=rot.channel_id)
    on_unreachable = AsyncMock()
    delivery = _delivery_for_channels({rot.channel_id: channel}, on_channel_unreachable=on_unreachable)

    server_err = make_http_exception(code=0, status=500)
    not_found_err = make_http_exception(code=10008, status=404, cls=discord.NotFound)

    # Prepare partial messages before dispatching so we can inject edit errors per message ID.
    channel.get_partial_message(601).edit = AsyncMock(side_effect=server_err)
    channel.get_partial_message(602).edit = AsyncMock(side_effect=server_err)
    channel.get_partial_message(603).edit = AsyncMock(side_effect=not_found_err)
    channel.get_partial_message(604).edit = AsyncMock(side_effect=not_found_err)

    expired_ci_http_err = make_checkin(
        rotation_id=rot.id,
        slot_id=slot.id,
        message_id=601,
        status=RotationCheckinStatus.EXPIRED,
    )
    expired_fill_http_err = make_fill(
        rotation_id=rot.id,
        slot_id=slot.id,
        prompt_message_id=602,
        status=RotationFillStatus.EXPIRED,
    )
    expired_ci_not_found = make_checkin(
        rotation_id=rot.id,
        slot_id=slot.id,
        message_id=603,
        status=RotationCheckinStatus.EXPIRED,
    )
    expired_fill_not_found = make_fill(
        rotation_id=rot.id,
        slot_id=slot.id,
        prompt_message_id=604,
        status=RotationFillStatus.EXPIRED,
    )
    wake = NextWakeDescriptor(
        wake_kind=RotationWakeKind.CHECKIN_DEADLINE,
        wake_at_utc=NOW,
        rotation_id=rot.id,
        target_id=expired_ci_http_err.id,
    )
    result = RotationWakeDispatchResult(
        wake=wake,
        dispatched_at_utc=NOW,
        server_id=rot.server_id,
        rotation_ids=(rot.id,),
        checkin_expire_result=ExpireDueCheckinsResult(
            rotation=rot,
            expired_checkins=(expired_ci_http_err, expired_ci_not_found),
        ),
        fill_expire_result=ExpireFillsResult(
            rotation=rot,
            expired_fills=(expired_fill_http_err, expired_fill_not_found),
        ),
    )

    with (
        patch.object(delivery_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(
            delivery,
            "_resolve_structure_meta",
            new=AsyncMock(return_value=(False, {slot.id: (team.name, slot)})),
        ),
    ):
        await delivery.handle_wake_dispatch_result(result)

    # Non-NotFound HTTP errors fall back to deleting the stale interactive prompt.
    channel.partial_msgs[601].delete.assert_awaited_once()
    channel.partial_msgs[602].delete.assert_awaited_once()
    # NotFound errors skip redundant delete calls.
    channel.partial_msgs[603].delete.assert_not_awaited()
    channel.partial_msgs[604].delete.assert_not_awaited()
    # Unknown Message (10008) and transient 500 errors must not auto-stop the rotation.
    on_unreachable.assert_not_awaited()


async def test_expired_prompt_exclusion_and_missing_slot_metadata() -> None:
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)
    missing_slot_id = make_slot(rotation_id=rot.id, team_id=team.id).id
    channel = make_channel(channel_id=rot.channel_id)
    delivery = _delivery_for_channels({rot.channel_id: channel})

    edited_ci = make_checkin(
        rotation_id=rot.id,
        slot_id=slot.id,
        message_id=701,
        status=RotationCheckinStatus.EXPIRED,
    )
    missing_meta_ci = make_checkin(
        rotation_id=rot.id,
        slot_id=missing_slot_id,
        message_id=702,
        status=RotationCheckinStatus.EXPIRED,
    )
    missing_meta_fill = make_fill(
        rotation_id=rot.id,
        slot_id=missing_slot_id,
        prompt_message_id=703,
        status=RotationFillStatus.EXPIRED,
    )
    wake = NextWakeDescriptor(
        wake_kind=RotationWakeKind.CHECKIN_DEADLINE,
        wake_at_utc=NOW,
        rotation_id=rot.id,
        target_id=edited_ci.id,
    )
    result = RotationWakeDispatchResult(
        wake=wake,
        dispatched_at_utc=NOW,
        server_id=rot.server_id,
        rotation_ids=(rot.id,),
        checkin_expire_result=ExpireDueCheckinsResult(
            rotation=rot,
            expired_checkins=(edited_ci, missing_meta_ci),
        ),
        fill_expire_result=ExpireFillsResult(
            rotation=rot,
            expired_fills=(missing_meta_fill,),
        ),
        cancelled_checkin_message_ids=(701,),
    )

    with (
        patch.object(delivery_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(
            delivery,
            "_resolve_structure_meta",
            new=AsyncMock(return_value=(False, {slot.id: (team.name, slot)})),
        ),
    ):
        await delivery.handle_wake_dispatch_result(result)

    # Successfully edited check-in is excluded from later cancelled-message deletion.
    channel.partial_msgs[701].edit.assert_awaited_once()
    channel.partial_msgs[701].delete.assert_not_awaited()
    # Missing slot metadata deletes expired prompts directly without attempting an edit.
    channel.partial_msgs[702].edit.assert_not_awaited()
    channel.partial_msgs[702].delete.assert_awaited_once()
    channel.partial_msgs[703].edit.assert_not_awaited()
    channel.partial_msgs[703].delete.assert_awaited_once()


async def test_expired_prompt_edit_unreachable_channel_triggers_callback() -> None:
    # Case 1: Check-in expiry hitting Forbidden (50013) stops rotation and skips remaining actions.
    rot_ci = make_rotation()
    team_ci = make_team(rotation_id=rot_ci.id)
    slot_ci = make_slot(rotation_id=rot_ci.id, team_id=team_ci.id)
    ch_ci = make_channel(channel_id=rot_ci.channel_id)
    cb_ci = AsyncMock()
    delivery_ci = _delivery_for_channels({rot_ci.channel_id: ch_ci}, on_channel_unreachable=cb_ci)

    ch_ci.get_partial_message(801).edit = AsyncMock(
        side_effect=make_http_exception(code=50013, status=403, cls=discord.Forbidden)
    )
    ci_first = make_checkin(
        rotation_id=rot_ci.id,
        slot_id=slot_ci.id,
        message_id=801,
        status=RotationCheckinStatus.EXPIRED,
    )
    ci_second = make_checkin(
        rotation_id=rot_ci.id,
        slot_id=slot_ci.id,
        message_id=802,
        status=RotationCheckinStatus.EXPIRED,
    )
    opened_fill = make_opened_fill(rotation=rot_ci, slot=slot_ci, team_name=team_ci.name)
    wake_ci = NextWakeDescriptor(
        wake_kind=RotationWakeKind.CHECKIN_DEADLINE,
        wake_at_utc=NOW,
        rotation_id=rot_ci.id,
        target_id=ci_first.id,
    )
    res_ci = RotationWakeDispatchResult(
        wake=wake_ci,
        dispatched_at_utc=NOW,
        server_id=rot_ci.server_id,
        rotation_ids=(rot_ci.id,),
        checkin_expire_result=ExpireDueCheckinsResult(
            rotation=rot_ci,
            expired_checkins=(ci_first, ci_second),
        ),
        cancelled_checkin_message_ids=(803,),
        opened_fills=(opened_fill,),
    )
    with (
        patch.object(delivery_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(
            delivery_ci,
            "_resolve_structure_meta",
            new=AsyncMock(return_value=(False, {slot_ci.id: (team_ci.name, slot_ci)})),
        ),
        patch.object(delivery_ci, "delete_channel_messages", new=AsyncMock()) as del_mock,
        patch.object(delivery_ci, "deliver_opened_fills", new=AsyncMock()) as deliver_fills_mock,
    ):
        await delivery_ci.handle_wake_dispatch_result(res_ci)

    cb_ci.assert_awaited_once_with(
        server_id=rot_ci.server_id,
        rotation_id=rot_ci.id,
        reason=RotationStopReason.MISSING_PERMISSIONS,
    )
    ch_ci.partial_msgs[801].delete.assert_not_awaited()
    assert 802 not in ch_ci.partial_msgs
    del_mock.assert_not_awaited()
    deliver_fills_mock.assert_not_awaited()

    # Case 2: Fill expiry hitting Unknown Channel (10003) triggers CHANNEL_DELETED and breaks loop.
    rot_del = make_rotation()
    team_del = make_team(rotation_id=rot_del.id)
    slot_del = make_slot(rotation_id=rot_del.id, team_id=team_del.id)
    ch_del = make_channel(channel_id=rot_del.channel_id)
    cb_del = AsyncMock()
    delivery_del = _delivery_for_channels({rot_del.channel_id: ch_del}, on_channel_unreachable=cb_del)

    ch_del.get_partial_message(811).edit = AsyncMock(
        side_effect=make_http_exception(code=10003, status=404, cls=discord.NotFound)
    )
    fill_first = make_fill(
        rotation_id=rot_del.id,
        slot_id=slot_del.id,
        prompt_message_id=811,
        status=RotationFillStatus.EXPIRED,
    )
    fill_second = make_fill(
        rotation_id=rot_del.id,
        slot_id=slot_del.id,
        prompt_message_id=812,
        status=RotationFillStatus.EXPIRED,
    )
    res_del = RotationWakeDispatchResult(
        wake=NextWakeDescriptor(
            wake_kind=RotationWakeKind.CHECKIN_DEADLINE,
            wake_at_utc=NOW,
            rotation_id=rot_del.id,
            target_id=fill_first.id,
        ),
        dispatched_at_utc=NOW,
        server_id=rot_del.server_id,
        rotation_ids=(rot_del.id,),
        fill_expire_result=ExpireFillsResult(
            rotation=rot_del,
            expired_fills=(fill_first, fill_second),
        ),
    )
    with (
        patch.object(delivery_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(
            delivery_del,
            "_resolve_structure_meta",
            new=AsyncMock(return_value=(False, {slot_del.id: (team_del.name, slot_del)})),
        ),
    ):
        await delivery_del.handle_wake_dispatch_result(res_del)

    cb_del.assert_awaited_once_with(
        server_id=rot_del.server_id,
        rotation_id=rot_del.id,
        reason=RotationStopReason.CHANNEL_DELETED,
    )
    ch_del.partial_msgs[811].delete.assert_not_awaited()
    assert 812 not in ch_del.partial_msgs

    # Case 3: Fill expiry hitting Thread Locked (50083) triggers CHANNEL_LOCKED without deleting.
    rot_lock = make_rotation()
    team_lock = make_team(rotation_id=rot_lock.id)
    slot_lock = make_slot(rotation_id=rot_lock.id, team_id=team_lock.id)
    ch_lock = make_channel(channel_id=rot_lock.channel_id)
    cb_lock = AsyncMock()
    delivery_lock = _delivery_for_channels({rot_lock.channel_id: ch_lock}, on_channel_unreachable=cb_lock)

    ch_lock.get_partial_message(821).edit = AsyncMock(side_effect=make_http_exception(code=50083, status=403))
    fill_locked = make_fill(
        rotation_id=rot_lock.id,
        slot_id=slot_lock.id,
        prompt_message_id=821,
        status=RotationFillStatus.EXPIRED,
    )
    res_lock = RotationWakeDispatchResult(
        wake=NextWakeDescriptor(
            wake_kind=RotationWakeKind.CHECKIN_DEADLINE,
            wake_at_utc=NOW,
            rotation_id=rot_lock.id,
            target_id=fill_locked.id,
        ),
        dispatched_at_utc=NOW,
        server_id=rot_lock.server_id,
        rotation_ids=(rot_lock.id,),
        fill_expire_result=ExpireFillsResult(
            rotation=rot_lock,
            expired_fills=(fill_locked,),
        ),
    )
    with (
        patch.object(delivery_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
        patch.object(
            delivery_lock,
            "_resolve_structure_meta",
            new=AsyncMock(return_value=(False, {slot_lock.id: (team_lock.name, slot_lock)})),
        ),
    ):
        await delivery_lock.handle_wake_dispatch_result(res_lock)

    cb_lock.assert_awaited_once_with(
        server_id=rot_lock.server_id,
        rotation_id=rot_lock.id,
        reason=RotationStopReason.CHANNEL_LOCKED,
    )
    ch_lock.partial_msgs[821].delete.assert_not_awaited()


async def test_handle_cover_dropped_handles_edit_failures_and_unreachable_channel() -> None:
    scenarios = (
        ("transient_http", make_http_exception(code=0, status=500), True, None, True),
        ("unknown_message", make_http_exception(code=10008, status=404, cls=discord.NotFound), False, None, True),
        (
            "missing_access",
            make_http_exception(code=50001, status=403, cls=discord.Forbidden),
            False,
            RotationStopReason.MISSING_PERMISSIONS,
            False,
        ),
    )
    for _label, error, expect_delete, expected_stop_reason, expect_deliver in scenarios:
        rot = make_rotation()
        team = make_team(rotation_id=rot.id)
        slot = make_slot(rotation_id=rot.id, team_id=team.id)
        channel = make_channel(channel_id=rot.channel_id)
        cb = AsyncMock()
        delivery = _delivery_for_channels({rot.channel_id: channel}, on_channel_unreachable=cb)
        interaction = make_interaction(channel=channel)

        msg_id = 950
        channel.get_partial_message(msg_id).edit = AsyncMock(side_effect=error)
        opened_fill = make_opened_fill(rotation=rot, slot=slot, team_name=team.name)
        vacate = VacateBlocksResult(
            rotation=rot,
            vacated_blocks=(),
            closed_sessions=(),
            cancelled_checkin_ids=(),
            cancelled_checkin_message_ids=(),
            cancelled_fill_ids=(),
            cancelled_fill_message_ids=(),
            opened_fills=(opened_fill,),
        )
        drop_result = DropCoverResult(
            rotation=rot,
            fill_request=make_fill(rotation_id=rot.id, slot_id=slot.id, holder_user_id=10),
            slot=slot,
            team_name=team.name,
            vacate_result=vacate,
            cancelled_fill_message_id=msg_id,
        )

        with (
            patch.object(delivery_mod, "resolve_rotation_embed_color", new=AsyncMock(return_value=0x111111)),
            patch.object(delivery_mod, "resolve_has_multiple_teams", new=AsyncMock(return_value=False)),
            patch.object(delivery, "deliver_opened_fills", new=AsyncMock()) as deliver_fills_mock,
        ):
            await delivery.handle_cover_dropped(interaction, drop_result)

        if expect_delete:
            channel.partial_msgs[msg_id].delete.assert_awaited_once()
        else:
            channel.partial_msgs[msg_id].delete.assert_not_awaited()

        if expected_stop_reason is None:
            cb.assert_not_awaited()
        else:
            cb.assert_awaited_once_with(
                server_id=rot.server_id,
                rotation_id=rot.id,
                reason=expected_stop_reason,
            )

        if expect_deliver:
            deliver_fills_mock.assert_awaited_once_with(
                rotation=rot,
                opened_fills=(opened_fill,),
                has_multiple_teams=False,
            )
        else:
            deliver_fills_mock.assert_not_awaited()
