"""Tests for the rotation v2 `RotationCog` slash commands, runtime lifecycle, and gateway listeners."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord import app_commands
from discord.ext import commands

from cogs.rotation import RotationCog, _RotationChannelTransformer, setup
from handlers.rotation_v2.runtime import RotationV2Runtime
from services.party.types import ALLOWED_PARTY_CHANNEL_TYPES
from services.rotation_v2.constants import RotationStopReason
from tests.cogs.helpers import invoke_cog_command
from utils.interactions import SLASH_DEFER_POLICY_EXTRA_KEY, SlashDeferPolicy


def _make_bot(*, connect_db: bool = False) -> MagicMock:
    bot = MagicMock(spec=commands.Bot)
    bot.connect_db = connect_db
    bot.wait_until_ready = AsyncMock()
    bot.add_dynamic_items = MagicMock()
    bot.guilds = ()
    return bot


async def test_setup_registers_rotation_cog_commands_policies_and_listeners():
    bot = commands.Bot(command_prefix=commands.when_mentioned, intents=discord.Intents.none(), help_command=None)

    await setup(bot)

    cog = bot.get_cog("RotationCog")
    assert isinstance(cog, RotationCog)
    assert cog.bot is bot
    assert isinstance(cog.runtime, RotationV2Runtime)
    assert {name for name, _ in cog.get_listeners()} == {
        "on_guild_channel_delete",
        "on_thread_delete",
        "on_raw_thread_delete",
        "on_thread_update",
        "on_guild_channel_update",
        "on_member_update",
        "on_member_remove",
        "on_raw_member_remove",
        "on_message",
    }

    # Rotations are slash-only (no mention command group).
    assert bot.get_command("rotation") is None

    slash_group = bot.tree.get_command("rotation")
    assert isinstance(slash_group, app_commands.Group)
    assert slash_group.guild_only is True

    direct_commands = {cmd.name for cmd in slash_group.commands if isinstance(cmd, app_commands.Command)}
    subgroups = {cmd.name for cmd in slash_group.commands if isinstance(cmd, app_commands.Group)}
    assert direct_commands == {
        "create",
        "list",
        "view",
        "availability",
        "schedule",
        "cover",
        "edit",
        "channel",
        "delete",
        "start",
        "stop",
        "join",
        "leave",
        "promote",
        "demote",
    }
    assert subgroups == {"member", "team", "slot"}

    member_group = slash_group.get_command("member")
    assert isinstance(member_group, app_commands.Group)
    assert {cmd.name for cmd in member_group.commands} == {"add", "remove"}

    team_group = slash_group.get_command("team")
    assert isinstance(team_group, app_commands.Group)
    assert {cmd.name for cmd in team_group.commands} == {"add", "rename", "remove"}

    slot_group = slash_group.get_command("slot")
    assert isinstance(slot_group, app_commands.Group)
    assert {cmd.name for cmd in slot_group.commands} == {
        "add",
        "rename",
        "remove",
        "priority",
        "assign",
        "unassign",
        "swap",
    }

    expected_direct_policies = {
        "create": SlashDeferPolicy.NONE,
        "list": SlashDeferPolicy.EPHEMERAL,
        "view": SlashDeferPolicy.EPHEMERAL_UNLESS_PUBLIC,
        "availability": SlashDeferPolicy.EPHEMERAL_UNLESS_PUBLIC,
        "schedule": SlashDeferPolicy.EPHEMERAL_UNLESS_PUBLIC,
        "cover": SlashDeferPolicy.EPHEMERAL,
        "edit": SlashDeferPolicy.EPHEMERAL,
        "channel": SlashDeferPolicy.EPHEMERAL,
        "delete": SlashDeferPolicy.EPHEMERAL,
        "start": SlashDeferPolicy.PUBLIC_IN_BOUND_ROTATION,
        "stop": SlashDeferPolicy.PUBLIC_IN_RUNNING_ROTATION,
        "join": SlashDeferPolicy.EPHEMERAL,
        "leave": SlashDeferPolicy.EPHEMERAL,
        "promote": SlashDeferPolicy.EPHEMERAL,
        "demote": SlashDeferPolicy.EPHEMERAL,
    }
    for name, policy in expected_direct_policies.items():
        cmd = slash_group.get_command(name)
        assert isinstance(cmd, app_commands.Command)
        assert cmd.extras[SLASH_DEFER_POLICY_EXTRA_KEY] is policy

    expected_member_policies = {
        "add": SlashDeferPolicy.EPHEMERAL_IF_USER,
        "remove": SlashDeferPolicy.EPHEMERAL,
    }
    for name, policy in expected_member_policies.items():
        cmd = member_group.get_command(name)
        assert isinstance(cmd, app_commands.Command)
        assert cmd.extras[SLASH_DEFER_POLICY_EXTRA_KEY] is policy

    for name in ("add", "rename", "remove"):
        cmd = team_group.get_command(name)
        assert isinstance(cmd, app_commands.Command)
        assert cmd.extras[SLASH_DEFER_POLICY_EXTRA_KEY] is SlashDeferPolicy.EPHEMERAL

    expected_slot_policies = {
        "add": SlashDeferPolicy.EPHEMERAL,
        "rename": SlashDeferPolicy.EPHEMERAL,
        "remove": SlashDeferPolicy.EPHEMERAL,
        "priority": SlashDeferPolicy.EPHEMERAL,
        "assign": SlashDeferPolicy.PUBLIC_IN_RUNNING_ROTATION,
        "unassign": SlashDeferPolicy.EPHEMERAL,
        "swap": SlashDeferPolicy.PUBLIC_IN_RUNNING_ROTATION,
    }
    for name, policy in expected_slot_policies.items():
        cmd = slot_group.get_command(name)
        assert isinstance(cmd, app_commands.Command)
        assert cmd.extras[SLASH_DEFER_POLICY_EXTRA_KEY] is policy

    transformer = _RotationChannelTransformer()
    assert transformer.type is discord.AppCommandOptionType.channel
    assert transformer.channel_types == list(ALLOWED_PARTY_CHANNEL_TYPES)
    raw_channel = MagicMock(spec=app_commands.AppCommandChannel)
    assert await transformer.transform(MagicMock(spec=discord.Interaction), raw_channel) is raw_channel


async def test_cog_load_and_unload_manage_runtime_only_when_connect_db_enabled():
    bot_no_db = _make_bot(connect_db=False)
    cog_no_db = RotationCog(bot_no_db)
    with (
        patch("cogs.rotation.set_rotation_v2_runtime") as mock_set_runtime,
        patch.object(cog_no_db.runtime, "start") as mock_start,
        patch.object(cog_no_db.runtime, "aclose", new=AsyncMock()) as mock_aclose,
    ):
        await cog_no_db.cog_load()
        mock_set_runtime.assert_not_called()
        mock_start.assert_not_called()
        await cog_no_db.cog_unload()
        mock_aclose.assert_awaited_once_with()

    bot_with_db = _make_bot(connect_db=True)
    cog_with_db = RotationCog(bot_with_db)
    call_order: list[str] = []
    with (
        patch(
            "cogs.rotation.set_rotation_v2_runtime",
            side_effect=lambda _rt: call_order.append("set"),
        ) as mock_set_runtime,
        patch.object(
            cog_with_db.runtime,
            "start",
            side_effect=lambda **_kwargs: call_order.append("start"),
        ) as mock_start,
        patch.object(cog_with_db.runtime, "aclose", new=AsyncMock()) as mock_aclose,
    ):
        await cog_with_db.cog_load()
        assert call_order == ["start", "set"]
        mock_set_runtime.assert_called_once_with(cog_with_db.runtime)
        mock_start.assert_called_once_with(
            register_dynamic_items=True,
            register_view_runtime=True,
            register_global_hooks=True,
        )
        await cog_with_db.cog_unload()
        mock_aclose.assert_awaited_once_with()


async def test_cog_load_does_not_publish_runtime_when_start_raises():
    bot_with_db = _make_bot(connect_db=True)
    cog = RotationCog(bot_with_db)
    with (
        patch("cogs.rotation.set_rotation_v2_runtime") as mock_set_runtime,
        patch.object(cog.runtime, "start", side_effect=RuntimeError("start failed")) as mock_start,
    ):
        with pytest.raises(RuntimeError, match="start failed"):
            await cog.cog_load()
        mock_start.assert_called_once_with(
            register_dynamic_items=True,
            register_view_runtime=True,
            register_global_hooks=True,
        )
        mock_set_runtime.assert_not_called()


async def test_autocomplete_and_slash_commands_delegate_to_v2_handlers():
    bot = _make_bot(connect_db=False)
    cog = RotationCog(bot)
    interaction = MagicMock(spec=discord.Interaction)
    member = MagicMock(spec=discord.Member)
    user = MagicMock(spec=discord.User)
    channel = MagicMock(spec=app_commands.AppCommandChannel)

    with (
        patch("cogs.rotation.handle_slash_rotation_alias_autocomplete", new=AsyncMock(return_value=[])) as mock_alias,
        patch("cogs.rotation.handle_slash_rotation_team_autocomplete", new=AsyncMock(return_value=[])) as mock_team,
        patch("cogs.rotation.handle_slash_rotation_slot_autocomplete", new=AsyncMock(return_value=[])) as mock_slot,
    ):
        await cog._autocomplete_all_rotations(interaction, "a")
        await cog._autocomplete_admin_rotations(interaction, "b")
        await cog._autocomplete_bound_teams(interaction, "t1")
        await cog._autocomplete_public_bound_teams(interaction, "t2")
        await cog._autocomplete_bound_slots(interaction, "s1")

    assert mock_alias.await_args_list[0].kwargs == {"interaction": interaction, "current": "a", "admin_only": False}
    assert mock_alias.await_args_list[1].kwargs == {"interaction": interaction, "current": "b", "admin_only": True}
    assert mock_team.await_args_list[0].kwargs == {
        "interaction": interaction,
        "current": "t1",
        "leader_or_admin_only": True,
    }
    assert mock_team.await_args_list[1].kwargs == {
        "interaction": interaction,
        "current": "t2",
        "leader_or_admin_only": False,
    }
    mock_slot.assert_awaited_once_with(
        interaction=interaction,
        current="s1",
        leader_or_admin_only=True,
    )

    with (
        patch("cogs.rotation.handle_slash_rotation_schedule", new=AsyncMock()) as mock_schedule,
        patch("cogs.rotation.handle_slash_rotation_cover", new=AsyncMock()) as mock_cover,
        patch("cogs.rotation.handle_slash_rotation_slot_unassign", new=AsyncMock()) as mock_unassign,
        patch("cogs.rotation.handle_slash_rotation_slot_assign", new=AsyncMock()) as mock_assign,
        patch("cogs.rotation.handle_slash_rotation_slot_swap", new=AsyncMock()) as mock_swap,
        patch("cogs.rotation.handle_slash_rotation_delete", new=AsyncMock()) as mock_delete,
        patch("cogs.rotation.handle_slash_rotation_channel", new=AsyncMock()) as mock_channel,
        patch("cogs.rotation.handle_slash_rotation_promote", new=AsyncMock()) as mock_promote,
        patch("cogs.rotation.handle_slash_rotation_demote", new=AsyncMock()) as mock_demote,
    ):
        await invoke_cog_command(cog.rotation_schedule_slash, cog, interaction, team="Team 1", public=True)
        await invoke_cog_command(cog.rotation_cover_slash, cog, interaction, when="now", duration="1h")
        await invoke_cog_command(
            cog.rotation_slot_unassign_slash,
            cog,
            interaction,
            slot="Top",
            when="8pm",
            duration="1h",
            team="Team 1",
        )
        await invoke_cog_command(
            cog.rotation_slot_assign_slash,
            cog,
            interaction,
            slot="Top",
            user=member,
            duration="2h",
            when="now",
            team="Team 1",
        )
        await invoke_cog_command(cog.rotation_slot_swap_slash, cog, interaction, slot_a="Top", slot_b="Bot")
        await invoke_cog_command(cog.delete_rotation_slash, cog, interaction, alias="ludi")
        await invoke_cog_command(cog.channel_rotation_slash, cog, interaction, channel=channel, alias="ludi")
        await invoke_cog_command(cog.promote_rotation_leader_slash, cog, interaction, user=member)
        await invoke_cog_command(cog.demote_rotation_leader_slash, cog, interaction, user=user)

    mock_schedule.assert_awaited_once_with(bot=bot, interaction=interaction, team="Team 1", public=True)
    mock_cover.assert_awaited_once_with(
        bot=bot,
        interaction=interaction,
        when="now",
        duration="1h",
        runtime=cog.runtime,
    )
    mock_unassign.assert_awaited_once_with(
        bot=bot,
        interaction=interaction,
        slot="Top",
        when="8pm",
        duration="1h",
        team="Team 1",
        runtime=cog.runtime,
    )
    mock_assign.assert_awaited_once_with(
        bot=bot,
        interaction=interaction,
        slot="Top",
        user=member,
        duration="2h",
        when="now",
        team="Team 1",
        runtime=cog.runtime,
    )
    mock_swap.assert_awaited_once_with(
        bot=bot,
        interaction=interaction,
        slot_a="Top",
        slot_b="Bot",
        runtime=cog.runtime,
    )
    mock_delete.assert_awaited_once_with(bot=bot, interaction=interaction, alias="ludi", runtime=cog.runtime)
    mock_channel.assert_awaited_once_with(
        bot=bot,
        interaction=interaction,
        channel=channel,
        alias="ludi",
        runtime=cog.runtime,
    )
    mock_promote.assert_awaited_once_with(interaction=interaction, user=member)
    mock_demote.assert_awaited_once_with(interaction=interaction, user=user)


async def test_remaining_slash_commands_delegate_to_v2_handlers():
    bot = _make_bot(connect_db=False)
    cog = RotationCog(bot)
    interaction = MagicMock(spec=discord.Interaction)
    member = MagicMock(spec=discord.Member)
    user = MagicMock(spec=discord.User)

    with (
        patch("cogs.rotation.handle_slash_rotation_create", new=AsyncMock()) as mock_create,
        patch("cogs.rotation.handle_slash_rotation_list", new=AsyncMock()) as mock_list,
        patch("cogs.rotation.handle_slash_rotation_view", new=AsyncMock()) as mock_view,
        patch("cogs.rotation.handle_slash_rotation_availability", new=AsyncMock()) as mock_availability,
        patch("cogs.rotation.handle_slash_rotation_edit", new=AsyncMock()) as mock_edit,
        patch("cogs.rotation.handle_slash_rotation_start", new=AsyncMock()) as mock_start,
        patch("cogs.rotation.handle_slash_rotation_stop", new=AsyncMock()) as mock_stop,
        patch("cogs.rotation.handle_slash_rotation_join", new=AsyncMock()) as mock_join,
        patch("cogs.rotation.handle_slash_rotation_leave", new=AsyncMock()) as mock_leave,
        patch("cogs.rotation.handle_slash_rotation_member_add", new=AsyncMock()) as mock_member_add,
        patch("cogs.rotation.handle_slash_rotation_member_remove", new=AsyncMock()) as mock_member_remove,
        patch("cogs.rotation.handle_slash_rotation_team_add", new=AsyncMock()) as mock_team_add,
        patch("cogs.rotation.handle_slash_rotation_team_rename", new=AsyncMock()) as mock_team_rename,
        patch("cogs.rotation.handle_slash_rotation_team_remove", new=AsyncMock()) as mock_team_remove,
        patch("cogs.rotation.handle_slash_rotation_slot_add", new=AsyncMock()) as mock_slot_add,
        patch("cogs.rotation.handle_slash_rotation_slot_rename", new=AsyncMock()) as mock_slot_rename,
        patch("cogs.rotation.handle_slash_rotation_slot_remove", new=AsyncMock()) as mock_slot_remove,
        patch("cogs.rotation.handle_slash_rotation_slot_priority", new=AsyncMock()) as mock_slot_priority,
    ):
        await invoke_cog_command(cog.create_rotation_slash, cog, interaction)
        await invoke_cog_command(cog.list_rotations_slash, cog, interaction)
        await invoke_cog_command(cog.view_rotation_slash, cog, interaction, alias="ludi", public=True)
        await invoke_cog_command(cog.rotation_availability_slash, cog, interaction, when="in 2h", public=True)
        await invoke_cog_command(cog.edit_rotation_slash, cog, interaction)
        await invoke_cog_command(cog.start_rotation_slash, cog, interaction)
        await invoke_cog_command(cog.stop_rotation_slash, cog, interaction)
        await invoke_cog_command(cog.join_rotation_slash, cog, interaction)
        await invoke_cog_command(cog.leave_rotation_slash, cog, interaction)
        await invoke_cog_command(cog.add_rotation_member_slash, cog, interaction, user=member)
        await invoke_cog_command(cog.remove_rotation_member_slash, cog, interaction, user=user)
        await invoke_cog_command(cog.add_rotation_team_slash, cog, interaction, name="Team 2")
        await invoke_cog_command(cog.rename_rotation_team_slash, cog, interaction, team="Team 2", name="Team B")
        await invoke_cog_command(cog.remove_rotation_team_slash, cog, interaction, team="Team B")
        await invoke_cog_command(cog.add_rotation_slot_slash, cog, interaction, name="Top", team="Team 1")
        await invoke_cog_command(
            cog.rename_rotation_slot_slash,
            cog,
            interaction,
            slot="Top",
            name="Mid",
            team="Team 1",
        )
        await invoke_cog_command(cog.remove_rotation_slot_slash, cog, interaction, slot="Mid", team="Team 1")
        await invoke_cog_command(cog.rotation_slot_priority_slash, cog, interaction, slot="Mid", team="Team 1")

    mock_create.assert_awaited_once_with(bot=bot, interaction=interaction, runtime=cog.runtime)
    mock_list.assert_awaited_once_with(interaction=interaction)
    mock_view.assert_awaited_once_with(
        bot=bot,
        interaction=interaction,
        alias="ludi",
        public=True,
        runtime=cog.runtime,
    )
    mock_availability.assert_awaited_once_with(bot=bot, interaction=interaction, when="in 2h", public=True)
    mock_edit.assert_awaited_once_with(interaction=interaction, runtime=cog.runtime)
    mock_start.assert_awaited_once_with(bot=bot, interaction=interaction, runtime=cog.runtime)
    mock_stop.assert_awaited_once_with(bot=bot, interaction=interaction, runtime=cog.runtime)
    mock_join.assert_awaited_once_with(bot=bot, interaction=interaction, runtime=cog.runtime)
    mock_leave.assert_awaited_once_with(bot=bot, interaction=interaction, runtime=cog.runtime)
    mock_member_add.assert_awaited_once_with(bot=bot, interaction=interaction, user=member, runtime=cog.runtime)
    mock_member_remove.assert_awaited_once_with(bot=bot, interaction=interaction, user=user, runtime=cog.runtime)
    mock_team_add.assert_awaited_once_with(interaction=interaction, name="Team 2", runtime=cog.runtime)
    mock_team_rename.assert_awaited_once_with(
        interaction=interaction,
        team="Team 2",
        name="Team B",
        runtime=cog.runtime,
    )
    mock_team_remove.assert_awaited_once_with(bot=bot, interaction=interaction, team="Team B", runtime=cog.runtime)
    mock_slot_add.assert_awaited_once_with(
        bot=bot,
        interaction=interaction,
        name="Top",
        team="Team 1",
        runtime=cog.runtime,
    )
    mock_slot_rename.assert_awaited_once_with(
        interaction=interaction,
        slot="Top",
        name="Mid",
        team="Team 1",
        runtime=cog.runtime,
    )
    mock_slot_remove.assert_awaited_once_with(
        bot=bot,
        interaction=interaction,
        slot="Mid",
        team="Team 1",
        runtime=cog.runtime,
    )
    mock_slot_priority.assert_awaited_once_with(bot=bot, interaction=interaction, slot="Mid", team="Team 1")


async def test_gateway_listeners_delegate_to_v2_handlers():
    bot = _make_bot(connect_db=True)
    cog = RotationCog(bot)
    guild = SimpleNamespace(id=111)
    channel = SimpleNamespace(id=555, guild=guild)
    thread = SimpleNamespace(id=666, guild=guild)
    raw_thread_cached = SimpleNamespace(guild_id=111, thread_id=666, thread=thread)
    raw_thread_uncached = SimpleNamespace(guild_id=111, thread_id=667, thread=None)
    member = MagicMock(spec=discord.Member)
    raw_member_cached = SimpleNamespace(guild_id=111, user=member)
    raw_member_uncached = SimpleNamespace(guild_id=111, user=SimpleNamespace(id=222))
    message = MagicMock(spec=discord.Message)

    with (
        patch("cogs.rotation.handle_rotation_v2_channel_or_thread_deleted", new=AsyncMock()) as mock_del,
        patch("cogs.rotation.handle_rotation_v2_thread_update", new=AsyncMock()) as mock_thread_upd,
        patch("cogs.rotation.handle_rotation_v2_channel_update", new=AsyncMock()) as mock_chan_upd,
        patch("cogs.rotation.handle_rotation_v2_member_update", new=AsyncMock()) as mock_mem_upd,
        patch("cogs.rotation.handle_rotation_v2_member_remove", new=AsyncMock()) as mock_mem_rem,
        patch("cogs.rotation.handle_rotation_v2_raw_member_remove", new=AsyncMock()) as mock_raw_rem,
        patch("cogs.rotation.handle_rotation_v2_message") as mock_msg,
    ):
        await cog.on_guild_channel_delete(channel)  # type: ignore[arg-type]
        await cog.on_thread_delete(thread)  # type: ignore[arg-type]
        await cog.on_raw_thread_delete(raw_thread_cached)  # type: ignore[arg-type]
        await cog.on_raw_thread_delete(raw_thread_uncached)  # type: ignore[arg-type]
        await cog.on_thread_update(thread, thread)  # type: ignore[arg-type]
        await cog.on_guild_channel_update(channel, channel)  # type: ignore[arg-type]
        await cog.on_member_update(member, member)
        await cog.on_member_remove(member)
        await cog.on_raw_member_remove(raw_member_cached)  # type: ignore[arg-type]
        await cog.on_raw_member_remove(raw_member_uncached)  # type: ignore[arg-type]
        await cog.on_message(message)

    assert [call.kwargs["channel_id"] for call in mock_del.await_args_list] == [555, 666, 667]
    assert all(call.kwargs["reason"] is RotationStopReason.CHANNEL_DELETED for call in mock_del.await_args_list)
    mock_thread_upd.assert_awaited_once_with(bot=bot, before=thread, after=thread, runtime=cog.runtime)
    mock_chan_upd.assert_awaited_once_with(bot=bot, before=channel, after=channel, runtime=cog.runtime)
    mock_mem_upd.assert_awaited_once_with(bot=bot, before=member, after=member, runtime=cog.runtime)
    mock_mem_rem.assert_awaited_once_with(bot=bot, member=member, runtime=cog.runtime)
    mock_raw_rem.assert_awaited_once_with(bot=bot, payload=raw_member_uncached, runtime=cog.runtime)
    mock_msg.assert_called_once_with(bot=bot, message=message, runtime=cog.runtime)
