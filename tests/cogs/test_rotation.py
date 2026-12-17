import asyncio
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import discord
import pytest
from discord import app_commands
from discord.ext import commands

from cogs.rotation import RotationCog, _RotationChannelTransformer, setup
from services.party.types import ALLOWED_PARTY_CHANNEL_TYPES
from services.rotation.hooks import RotationRecomputeWorker
from services.rotation_hooks import (
    clear_rotation_hook_listeners,
    notify_rotation_server_config_updated,
    notify_rotation_user_updated,
)
from utils.interactions import SLASH_DEFER_POLICY_EXTRA_KEY, SlashDeferPolicy


def _make_bot(*, connect_db: bool = False) -> MagicMock:
    bot = MagicMock(spec=commands.Bot)
    bot.connect_db = connect_db
    bot.wait_until_ready = AsyncMock()
    return bot


async def test_setup_registers_rotation_cog_slash_group_subgroup_and_policies():
    bot = commands.Bot(command_prefix=commands.when_mentioned, intents=discord.Intents.none(), help_command=None)

    await setup(bot)

    cog = bot.get_cog("RotationCog")
    assert isinstance(cog, RotationCog)
    assert cog.bot is bot
    assert isinstance(cog.recompute_worker, RotationRecomputeWorker)
    assert cog.recompute_worker.is_running is False
    assert {name for name, _ in cog.get_listeners()} == {
        "on_guild_channel_delete",
        "on_thread_delete",
        "on_raw_thread_delete",
        "on_member_update",
        "on_member_remove",
        "on_raw_member_remove",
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

    expected_policies = {
        "create": SlashDeferPolicy.NONE,
        "list": SlashDeferPolicy.EPHEMERAL,
        "view": SlashDeferPolicy.EPHEMERAL_UNLESS_PUBLIC,
        "availability": SlashDeferPolicy.EPHEMERAL_UNLESS_PUBLIC,
        "edit": SlashDeferPolicy.EPHEMERAL,
        "channel": SlashDeferPolicy.EPHEMERAL,
        "delete": SlashDeferPolicy.EPHEMERAL,
        "start": SlashDeferPolicy.PUBLIC_IN_BOUND_ROTATION,
        "stop": SlashDeferPolicy.PUBLIC_IN_BOUND_ROTATION,
        "join": SlashDeferPolicy.EPHEMERAL,
        "leave": SlashDeferPolicy.EPHEMERAL,
        "promote": SlashDeferPolicy.EPHEMERAL,
        "demote": SlashDeferPolicy.EPHEMERAL,
    }
    for cmd_name, expected_policy in expected_policies.items():
        cmd = slash_group.get_command(cmd_name)
        assert isinstance(cmd, app_commands.Command)
        assert cmd.extras[SLASH_DEFER_POLICY_EXTRA_KEY] is expected_policy

    member_add = member_group.get_command("add")
    member_remove = member_group.get_command("remove")
    assert isinstance(member_add, app_commands.Command)
    assert isinstance(member_remove, app_commands.Command)
    assert member_add.extras[SLASH_DEFER_POLICY_EXTRA_KEY] is SlashDeferPolicy.EPHEMERAL_IF_USER
    assert member_remove.extras[SLASH_DEFER_POLICY_EXTRA_KEY] is SlashDeferPolicy.EPHEMERAL

    # Verify (Admin) and (Leader/Admin) description prefixes.
    for admin_cmd in ("create", "channel", "delete"):
        assert slash_group.get_command(admin_cmd).description.startswith("(Admin) ")
    for lead_cmd in ("edit", "start", "stop", "promote", "demote"):
        assert slash_group.get_command(lead_cmd).description.startswith("(Leader/Admin) ")
    assert member_group.description.startswith("(Leader/Admin) ")
    assert member_add.description.startswith("(Leader/Admin) ")
    assert member_remove.description.startswith("(Leader/Admin) ")

    assert team_group.description.startswith("(Leader/Admin) ")
    for cmd_name in ("add", "rename", "remove"):
        subcmd = team_group.get_command(cmd_name)
        assert isinstance(subcmd, app_commands.Command)
        assert subcmd.extras[SLASH_DEFER_POLICY_EXTRA_KEY] is SlashDeferPolicy.EPHEMERAL
        assert subcmd.description.startswith("(Leader/Admin) ")

    assert slot_group.description.startswith("(Leader/Admin) ")
    expected_slot_policies = {
        "add": SlashDeferPolicy.EPHEMERAL,
        "rename": SlashDeferPolicy.EPHEMERAL,
        "remove": SlashDeferPolicy.EPHEMERAL,
        "priority": SlashDeferPolicy.EPHEMERAL,
        "assign": SlashDeferPolicy.PUBLIC_IN_RUNNING_ROTATION,
        "unassign": SlashDeferPolicy.PUBLIC_IN_RUNNING_ROTATION,
        "swap": SlashDeferPolicy.PUBLIC_IN_RUNNING_ROTATION,
    }
    for cmd_name, expected_policy in expected_slot_policies.items():
        subcmd = slot_group.get_command(cmd_name)
        assert isinstance(subcmd, app_commands.Command)
        assert subcmd.extras[SLASH_DEFER_POLICY_EXTRA_KEY] is expected_policy
        assert subcmd.description.startswith("(Leader/Admin) ")

    # Parameter schemas & autocompletes.
    for no_param_cmd in ("create", "list", "edit", "start", "stop", "join", "leave"):
        assert slash_group.get_command(no_param_cmd).parameters == []

    view_cmd = slash_group.get_command("view")
    assert [(p.name, p.required, p.type) for p in view_cmd.parameters] == [
        ("alias", False, discord.AppCommandOptionType.string),
        ("public", False, discord.AppCommandOptionType.boolean),
    ]
    assert view_cmd._params["alias"].autocomplete is cog._autocomplete_all_rotations.__func__

    avail_cmd = slash_group.get_command("availability")
    assert [(p.name, p.required, p.type) for p in avail_cmd.parameters] == [
        ("when", False, discord.AppCommandOptionType.string),
        ("public", False, discord.AppCommandOptionType.boolean),
    ]

    channel_cmd = slash_group.get_command("channel")
    assert [(p.name, p.required, p.type) for p in channel_cmd.parameters] == [
        ("channel", True, discord.AppCommandOptionType.channel),
        ("alias", False, discord.AppCommandOptionType.string),
    ]
    assert channel_cmd.parameters[0].channel_types == list(ALLOWED_PARTY_CHANNEL_TYPES)
    assert isinstance(channel_cmd._params["channel"]._annotation, _RotationChannelTransformer)
    assert channel_cmd._params["alias"].autocomplete is cog._autocomplete_admin_rotations.__func__

    delete_cmd = slash_group.get_command("delete")
    assert [(p.name, p.required, p.type) for p in delete_cmd.parameters] == [
        ("alias", False, discord.AppCommandOptionType.string),
    ]
    assert delete_cmd._params["alias"].autocomplete is cog._autocomplete_admin_rotations.__func__

    promote_cmd = slash_group.get_command("promote")
    assert [(p.name, p.required, p.type) for p in promote_cmd.parameters] == [
        ("user", True, discord.AppCommandOptionType.user),
    ]
    assert isinstance(promote_cmd._params["user"]._annotation, app_commands.transformers.MemberTransformer)

    demote_cmd = slash_group.get_command("demote")
    assert [(p.name, p.required, p.type) for p in demote_cmd.parameters] == [
        ("user", True, discord.AppCommandOptionType.user),
    ]
    assert isinstance(demote_cmd._params["user"]._annotation, app_commands.transformers.IdentityTransformer)

    assert [(p.name, p.required, p.type) for p in member_add.parameters] == [
        ("user", False, discord.AppCommandOptionType.user),
    ]
    assert isinstance(member_add._params["user"]._annotation, app_commands.transformers.MemberTransformer)

    assert [(p.name, p.required, p.type) for p in member_remove.parameters] == [
        ("user", True, discord.AppCommandOptionType.user),
    ]
    assert isinstance(member_remove._params["user"]._annotation, app_commands.transformers.IdentityTransformer)

    team_add = team_group.get_command("add")
    team_rename = team_group.get_command("rename")
    team_remove = team_group.get_command("remove")
    assert isinstance(team_add, app_commands.Command)
    assert isinstance(team_rename, app_commands.Command)
    assert isinstance(team_remove, app_commands.Command)
    assert [(p.name, p.required, p.type) for p in team_add.parameters] == [
        ("name", True, discord.AppCommandOptionType.string),
    ]
    assert [(p.name, p.required, p.type) for p in team_rename.parameters] == [
        ("team", True, discord.AppCommandOptionType.string),
        ("name", True, discord.AppCommandOptionType.string),
    ]
    assert team_rename._params["team"].autocomplete is cog._autocomplete_bound_teams.__func__
    assert [(p.name, p.required, p.type) for p in team_remove.parameters] == [
        ("team", True, discord.AppCommandOptionType.string),
    ]
    assert team_remove._params["team"].autocomplete is cog._autocomplete_bound_teams.__func__

    slot_add = slot_group.get_command("add")
    slot_rename = slot_group.get_command("rename")
    slot_remove = slot_group.get_command("remove")
    slot_priority = slot_group.get_command("priority")
    assert isinstance(slot_add, app_commands.Command)
    assert isinstance(slot_rename, app_commands.Command)
    assert isinstance(slot_remove, app_commands.Command)
    assert isinstance(slot_priority, app_commands.Command)
    assert [(p.name, p.required, p.type) for p in slot_add.parameters] == [
        ("name", True, discord.AppCommandOptionType.string),
        ("team", False, discord.AppCommandOptionType.string),
    ]
    assert slot_add._params["team"].autocomplete is cog._autocomplete_bound_teams.__func__
    assert [(p.name, p.required, p.type) for p in slot_rename.parameters] == [
        ("slot", True, discord.AppCommandOptionType.string),
        ("name", True, discord.AppCommandOptionType.string),
        ("team", False, discord.AppCommandOptionType.string),
    ]
    assert slot_rename._params["slot"].autocomplete is cog._autocomplete_bound_slots.__func__
    assert slot_rename._params["team"].autocomplete is cog._autocomplete_bound_teams.__func__
    assert [(p.name, p.required, p.type) for p in slot_remove.parameters] == [
        ("slot", True, discord.AppCommandOptionType.string),
        ("team", False, discord.AppCommandOptionType.string),
    ]
    assert slot_remove._params["slot"].autocomplete is cog._autocomplete_bound_slots.__func__
    assert slot_remove._params["team"].autocomplete is cog._autocomplete_bound_teams.__func__
    assert [(p.name, p.required, p.type) for p in slot_priority.parameters] == [
        ("slot", True, discord.AppCommandOptionType.string),
        ("team", False, discord.AppCommandOptionType.string),
    ]
    assert slot_priority._params["slot"].autocomplete is cog._autocomplete_bound_slots.__func__
    assert slot_priority._params["team"].autocomplete is cog._autocomplete_bound_teams.__func__

    slot_assign = slot_group.get_command("assign")
    slot_unassign = slot_group.get_command("unassign")
    slot_swap = slot_group.get_command("swap")
    assert isinstance(slot_assign, app_commands.Command)
    assert isinstance(slot_unassign, app_commands.Command)
    assert isinstance(slot_swap, app_commands.Command)
    assert [(p.name, p.required, p.type) for p in slot_assign.parameters] == [
        ("slot", True, discord.AppCommandOptionType.string),
        ("user", True, discord.AppCommandOptionType.user),
        ("duration", False, discord.AppCommandOptionType.string),
        ("when", False, discord.AppCommandOptionType.string),
        ("team", False, discord.AppCommandOptionType.string),
    ]
    assert isinstance(slot_assign._params["user"]._annotation, app_commands.transformers.MemberTransformer)
    assert slot_assign._params["slot"].autocomplete is cog._autocomplete_bound_slots.__func__
    assert slot_assign._params["team"].autocomplete is cog._autocomplete_bound_teams.__func__

    assert [(p.name, p.required, p.type) for p in slot_unassign.parameters] == [
        ("slot", True, discord.AppCommandOptionType.string),
        ("when", False, discord.AppCommandOptionType.string),
        ("team", False, discord.AppCommandOptionType.string),
    ]
    assert slot_unassign._params["slot"].autocomplete is cog._autocomplete_bound_slots.__func__
    assert slot_unassign._params["team"].autocomplete is cog._autocomplete_bound_teams.__func__

    assert [(p.name, p.required, p.type) for p in slot_swap.parameters] == [
        ("slot_a", True, discord.AppCommandOptionType.string),
        ("slot_b", True, discord.AppCommandOptionType.string),
    ]
    assert slot_swap._params["slot_a"].autocomplete is cog._autocomplete_bound_slots.__func__
    assert slot_swap._params["slot_b"].autocomplete is cog._autocomplete_bound_slots.__func__

    # Verify no user-facing slash command or parameter description uses internal "seed" terminology.
    for cmd in slash_group.walk_commands():
        assert "seed" not in cmd.description.lower()
        if isinstance(cmd, app_commands.Command):
            for param in cmd.parameters:
                assert "seed" not in param.description.lower()


async def test_rotation_channel_transformer_preserves_raw_wrapper():
    transformer = _RotationChannelTransformer()
    assert transformer.type is discord.AppCommandOptionType.channel
    assert transformer.channel_types == list(ALLOWED_PARTY_CHANNEL_TYPES)

    interaction = MagicMock(spec=discord.Interaction)
    raw_thread = MagicMock(spec=app_commands.AppCommandThread)
    raw_thread.resolve = MagicMock(return_value=None)
    result = await transformer.transform(interaction, raw_thread)
    assert result is raw_thread
    raw_thread.resolve.assert_not_called()


async def test_autocomplete_callbacks_delegate_to_handler():
    bot = _make_bot()
    cog = RotationCog(bot)
    interaction = MagicMock(spec=discord.Interaction)
    sentinel = [app_commands.Choice(name="hene - Henesys", value="hene")]

    for method_name, expected_scope in (
        ("_autocomplete_all_rotations", "all"),
        ("_autocomplete_admin_rotations", "admin"),
    ):
        with patch(
            "cogs.rotation.handle_slash_rotation_alias_autocomplete",
            new=AsyncMock(return_value=sentinel),
        ) as mock_ac:
            result = await getattr(cog, method_name)(interaction, "he")
        assert result == sentinel
        mock_ac.assert_awaited_once_with(
            interaction=interaction,
            current="he",
            scope=expected_scope,
        )

    team_sentinel = [app_commands.Choice(name="ch19", value="ch19")]
    with patch(
        "cogs.rotation.handle_slash_rotation_team_autocomplete",
        new=AsyncMock(return_value=team_sentinel),
    ) as mock_team_ac:
        team_result = await cog._autocomplete_bound_teams(interaction, "ch")
    assert team_result == team_sentinel
    mock_team_ac.assert_awaited_once_with(
        interaction=interaction,
        current="ch",
        scope="leader_or_admin",
    )

    slot_sentinel = [app_commands.Choice(name="Top", value="Top")]
    with patch(
        "cogs.rotation.handle_slash_rotation_slot_autocomplete",
        new=AsyncMock(return_value=slot_sentinel),
    ) as mock_slot_ac:
        slot_result = await cog._autocomplete_bound_slots(interaction, "To")
    assert slot_result == slot_sentinel
    mock_slot_ac.assert_awaited_once_with(
        interaction=interaction,
        current="To",
        scope="leader_or_admin",
    )


async def test_slash_callbacks_delegate_to_handlers():
    bot = _make_bot()
    cog = RotationCog(bot)
    interaction = MagicMock(spec=discord.Interaction)
    member = MagicMock(spec=discord.Member)
    user = MagicMock(spec=discord.User)
    channel = MagicMock(spec=app_commands.AppCommandChannel)

    with patch("cogs.rotation.handle_slash_rotation_create", new=AsyncMock()) as mock_h:
        await cog.create_rotation_slash.callback(cog, interaction)
    mock_h.assert_awaited_once_with(bot=bot, interaction=interaction)

    with patch("cogs.rotation.handle_slash_rotation_list", new=AsyncMock()) as mock_h:
        await cog.list_rotations_slash.callback(cog, interaction)
    mock_h.assert_awaited_once_with(interaction=interaction)

    with patch("cogs.rotation.handle_slash_rotation_view", new=AsyncMock()) as mock_h:
        await cog.view_rotation_slash.callback(cog, interaction, alias="hene", public=True)
    mock_h.assert_awaited_once_with(bot=bot, interaction=interaction, alias="hene", public=True)

    with patch("cogs.rotation.handle_slash_rotation_availability", new=AsyncMock()) as mock_h:
        await cog.rotation_availability_slash.callback(cog, interaction, when="in 2hrs", public=True)
    mock_h.assert_awaited_once_with(bot=bot, interaction=interaction, when="in 2hrs", public=True)

    with patch("cogs.rotation.handle_slash_rotation_edit", new=AsyncMock()) as mock_h:
        await cog.edit_rotation_slash.callback(cog, interaction)
    mock_h.assert_awaited_once_with(interaction=interaction)

    with patch("cogs.rotation.handle_slash_rotation_channel", new=AsyncMock()) as mock_h:
        await cog.channel_rotation_slash.callback(cog, interaction, channel=channel, alias="hene")
    mock_h.assert_awaited_once_with(bot=bot, interaction=interaction, channel=channel, alias="hene")

    with patch("cogs.rotation.handle_slash_rotation_delete", new=AsyncMock()) as mock_h:
        await cog.delete_rotation_slash.callback(cog, interaction, alias="hene")
    mock_h.assert_awaited_once_with(interaction=interaction, alias="hene")

    with patch("cogs.rotation.handle_slash_rotation_start", new=AsyncMock()) as mock_h:
        await cog.start_rotation_slash.callback(cog, interaction)
    mock_h.assert_awaited_once_with(bot=bot, interaction=interaction)

    with patch("cogs.rotation.handle_slash_rotation_stop", new=AsyncMock()) as mock_h:
        await cog.stop_rotation_slash.callback(cog, interaction)
    mock_h.assert_awaited_once_with(bot=bot, interaction=interaction)

    with patch("cogs.rotation.handle_slash_rotation_join", new=AsyncMock()) as mock_h:
        await cog.join_rotation_slash.callback(cog, interaction)
    mock_h.assert_awaited_once_with(interaction=interaction)

    with patch("cogs.rotation.handle_slash_rotation_leave", new=AsyncMock()) as mock_h:
        await cog.leave_rotation_slash.callback(cog, interaction)
    mock_h.assert_awaited_once_with(interaction=interaction)

    with patch("cogs.rotation.handle_slash_rotation_promote", new=AsyncMock()) as mock_h:
        await cog.promote_rotation_leader_slash.callback(cog, interaction, user=member)
    mock_h.assert_awaited_once_with(interaction=interaction, user=member)

    with patch("cogs.rotation.handle_slash_rotation_demote", new=AsyncMock()) as mock_h:
        await cog.demote_rotation_leader_slash.callback(cog, interaction, user=user)
    mock_h.assert_awaited_once_with(interaction=interaction, user=user)

    with patch("cogs.rotation.handle_slash_rotation_member_add", new=AsyncMock()) as mock_h:
        await cog.add_rotation_member_slash.callback(cog, interaction, user=member)
    mock_h.assert_awaited_once_with(interaction=interaction, user=member)

    with patch("cogs.rotation.handle_slash_rotation_member_add", new=AsyncMock()) as mock_h:
        await cog.add_rotation_member_slash.callback(cog, interaction)
    mock_h.assert_awaited_once_with(interaction=interaction, user=None)

    with patch("cogs.rotation.handle_slash_rotation_member_remove", new=AsyncMock()) as mock_h:
        await cog.remove_rotation_member_slash.callback(cog, interaction, user=user)
    mock_h.assert_awaited_once_with(interaction=interaction, user=user)

    with patch("cogs.rotation.handle_slash_rotation_team_add", new=AsyncMock()) as mock_h:
        await cog.add_rotation_team_slash.callback(cog, interaction, name="ch19")
    mock_h.assert_awaited_once_with(interaction=interaction, name="ch19")

    with patch("cogs.rotation.handle_slash_rotation_team_rename", new=AsyncMock()) as mock_h:
        await cog.rename_rotation_team_slash.callback(cog, interaction, team="ch19", name="CH19")
    mock_h.assert_awaited_once_with(interaction=interaction, team="ch19", name="CH19")

    with patch("cogs.rotation.handle_slash_rotation_team_remove", new=AsyncMock()) as mock_h:
        await cog.remove_rotation_team_slash.callback(cog, interaction, team="ch19")
    mock_h.assert_awaited_once_with(interaction=interaction, team="ch19")

    with patch("cogs.rotation.handle_slash_rotation_slot_add", new=AsyncMock()) as mock_h:
        await cog.add_rotation_slot_slash.callback(cog, interaction, name="Top", team="ch19")
    mock_h.assert_awaited_once_with(interaction=interaction, name="Top", team="ch19")

    with patch("cogs.rotation.handle_slash_rotation_slot_add", new=AsyncMock()) as mock_h:
        await cog.add_rotation_slot_slash.callback(cog, interaction, name="Top")
    mock_h.assert_awaited_once_with(interaction=interaction, name="Top", team=None)

    with patch("cogs.rotation.handle_slash_rotation_slot_rename", new=AsyncMock()) as mock_h:
        await cog.rename_rotation_slot_slash.callback(cog, interaction, slot="Top", name="Bottom", team="ch19")
    mock_h.assert_awaited_once_with(interaction=interaction, slot="Top", name="Bottom", team="ch19")

    with patch("cogs.rotation.handle_slash_rotation_slot_remove", new=AsyncMock()) as mock_h:
        await cog.remove_rotation_slot_slash.callback(cog, interaction, slot="Top", team="ch19")
    mock_h.assert_awaited_once_with(interaction=interaction, slot="Top", team="ch19")

    with patch("cogs.rotation.handle_slash_rotation_slot_priority", new=AsyncMock()) as mock_h:
        await cog.rotation_slot_priority_slash.callback(cog, interaction, slot="Top", team="ch19")
    mock_h.assert_awaited_once_with(interaction=interaction, slot="Top", team="ch19")

    with patch("cogs.rotation.handle_slash_rotation_slot_assign", new=AsyncMock()) as mock_h:
        await cog.rotation_slot_assign_slash.callback(
            cog,
            interaction,
            slot="Top",
            user=member,
            duration="2h",
            when="in 1h",
            team="ch19",
        )
    mock_h.assert_awaited_once_with(
        bot=bot,
        interaction=interaction,
        slot="Top",
        user=member,
        duration="2h",
        when="in 1h",
        team="ch19",
    )

    with patch("cogs.rotation.handle_slash_rotation_slot_unassign", new=AsyncMock()) as mock_h:
        await cog.rotation_slot_unassign_slash.callback(cog, interaction, slot="Top", when="in 1h", team="ch19")
    mock_h.assert_awaited_once_with(
        bot=bot,
        interaction=interaction,
        slot="Top",
        when="in 1h",
        team="ch19",
    )

    with patch("cogs.rotation.handle_slash_rotation_slot_swap", new=AsyncMock()) as mock_h:
        await cog.rotation_slot_swap_slash.callback(cog, interaction, slot_a="Top", slot_b="Bottom")
    mock_h.assert_awaited_once_with(
        bot=bot,
        interaction=interaction,
        slot_a="Top",
        slot_b="Bottom",
    )


async def test_channel_and_thread_delete_listeners_delegate_to_handler():
    bot = _make_bot()
    cog = RotationCog(bot)

    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 555
    channel.guild = MagicMock(spec=discord.Guild)
    channel.guild.id = 111

    with patch("cogs.rotation.handle_rotation_channel_or_thread_deleted", new=AsyncMock()) as mock_h:
        await cog.on_guild_channel_delete(channel)
    mock_h.assert_awaited_once_with(
        bot=bot,
        guild_id=111,
        channel_id=555,
        reason="channel_deleted",
    )

    thread = MagicMock(spec=discord.Thread)
    thread.id = 777
    thread.guild = MagicMock(spec=discord.Guild)
    thread.guild.id = 111

    with patch("cogs.rotation.handle_rotation_channel_or_thread_deleted", new=AsyncMock()) as mock_h:
        await cog.on_thread_delete(thread)
    mock_h.assert_awaited_once_with(
        bot=bot,
        guild_id=111,
        channel_id=777,
        reason="thread_deleted",
    )

    uncached_payload = MagicMock(spec=discord.RawThreadDeleteEvent)
    uncached_payload.thread = None
    uncached_payload.guild_id = 111
    uncached_payload.thread_id = 888

    with patch("cogs.rotation.handle_rotation_channel_or_thread_deleted", new=AsyncMock()) as mock_h:
        await cog.on_raw_thread_delete(uncached_payload)
    mock_h.assert_awaited_once_with(
        bot=bot,
        guild_id=111,
        channel_id=888,
        reason="thread_deleted",
    )

    cached_payload = MagicMock(spec=discord.RawThreadDeleteEvent)
    cached_payload.thread = thread
    cached_payload.guild_id = 111
    cached_payload.thread_id = 777

    with patch("cogs.rotation.handle_rotation_channel_or_thread_deleted", new=AsyncMock()) as mock_h:
        await cog.on_raw_thread_delete(cached_payload)
    mock_h.assert_not_awaited()


async def test_member_listeners_delegate_to_handlers():
    bot = _make_bot()
    cog = RotationCog(bot)
    before = MagicMock(spec=discord.Member)
    after = MagicMock(spec=discord.Member)
    member = MagicMock(spec=discord.Member)

    with patch("cogs.rotation.handle_rotation_member_update", new=AsyncMock()) as mock_update:
        await cog.on_member_update(before, after)
    mock_update.assert_awaited_once_with(bot=bot, before=before, after=after)

    with patch("cogs.rotation.handle_rotation_member_remove", new=AsyncMock()) as mock_remove:
        await cog.on_member_remove(member)
    mock_remove.assert_awaited_once_with(bot=bot, member=member)

    uncached_payload = MagicMock(spec=discord.RawMemberRemoveEvent)
    uncached_payload.user = MagicMock(spec=discord.User)
    with patch("cogs.rotation.handle_rotation_raw_member_remove", new=AsyncMock()) as mock_raw_remove:
        await cog.on_raw_member_remove(uncached_payload)
    mock_raw_remove.assert_awaited_once_with(bot=bot, payload=uncached_payload)

    cached_payload = MagicMock(spec=discord.RawMemberRemoveEvent)
    cached_payload.user = member
    with patch("cogs.rotation.handle_rotation_raw_member_remove", new=AsyncMock()) as mock_raw_remove:
        await cog.on_raw_member_remove(cached_payload)
    mock_raw_remove.assert_not_awaited()


async def test_recompute_worker_lifecycle_and_hook_registration():
    try:
        # Does not start or register listeners when connect_db=False or attribute is missing.
        cog_no_db = RotationCog(_make_bot(connect_db=False))
        with patch.object(cog_no_db.recompute_worker, "enqueue_user_update") as mock_enq_user:
            await cog_no_db.cog_load()
            notify_rotation_user_updated(user_id=222, server_id=111)
        assert cog_no_db.recompute_worker.is_running is False
        mock_enq_user.assert_not_called()

        bot_no_attr = MagicMock(spec=commands.Bot)
        cog_no_attr = RotationCog(bot_no_attr)
        with patch.object(cog_no_attr.recompute_worker, "enqueue_server_config_update") as mock_enq_srv:
            await cog_no_attr.cog_load()
            notify_rotation_server_config_updated(server_id=111)
        assert cog_no_attr.recompute_worker.is_running is False
        mock_enq_srv.assert_not_called()

        # Starts worker and wires notifier hooks when connect_db=True, and skips double-start.
        bot_with_db = _make_bot(connect_db=True)
        cog = RotationCog(bot_with_db)
        with patch.object(cog.recompute_worker, "start") as mock_start:
            await cog.cog_load()
        mock_start.assert_called_once_with()

        with (
            patch.object(cog.recompute_worker, "start") as mock_start,
            patch.object(RotationRecomputeWorker, "is_running", new_callable=PropertyMock, return_value=True),
        ):
            await cog.cog_load()
        mock_start.assert_not_called()

        notify_rotation_user_updated(user_id=222, server_id=111)
        notify_rotation_server_config_updated(server_id=111)
        assert cog.recompute_worker._pending_users == {222: {111}}
        assert cog.recompute_worker._pending_servers == {111}
        cog.recompute_worker._pending_users.clear()
        cog.recompute_worker._pending_servers.clear()

        # Unload closes worker and unregisters listeners even if aclose raises.
        with (
            patch.object(cog.recompute_worker, "aclose", new=AsyncMock(side_effect=RuntimeError("boom"))),
            pytest.raises(RuntimeError, match="boom"),
        ):
            await cog.cog_unload()

        # Listeners are unregistered even when aclose() raises.
        notify_rotation_user_updated(user_id=222, server_id=111)
        notify_rotation_server_config_updated(server_id=111)
        assert cog.recompute_worker.has_pending_work is False

        # Unloading an older cog never clears a newer cog's registered listeners.
        new_cog = RotationCog(_make_bot(connect_db=True))
        with patch.object(new_cog.recompute_worker, "start"):
            await new_cog.cog_load()
        with patch.object(cog.recompute_worker, "aclose", new=AsyncMock()):
            await cog.cog_unload()

        notify_rotation_user_updated(user_id=333, server_id=444)
        notify_rotation_server_config_updated(server_id=444)
        assert new_cog.recompute_worker._pending_users == {333: {444}}
        assert new_cog.recompute_worker._pending_servers == {444}

        with patch.object(new_cog.recompute_worker, "aclose", new=AsyncMock()) as mock_aclose:
            await new_cog.cog_unload()
        mock_aclose.assert_awaited_once_with()

        # Helper callbacks delegate to bot readiness and DB initialization check.
        await cog._wait_until_ready()
        bot_with_db.wait_until_ready.assert_awaited_once_with()
        with patch("cogs.rotation.is_client_initialized", return_value=False):
            assert cog._is_db_initialized() is False
        with patch("cogs.rotation.is_client_initialized", return_value=True):
            assert cog._is_db_initialized() is True
    finally:
        clear_rotation_hook_listeners()


async def test_recompute_worker_end_to_end_cog_load_and_unload():
    ready_event = asyncio.Event()
    offline_reconciled = asyncio.Event()
    server_reconciled = asyncio.Event()
    user_reconciled = asyncio.Event()

    bot = _make_bot(connect_db=True)
    bot.wait_until_ready = AsyncMock(side_effect=ready_event.wait)

    async def _fake_offline(**_kwargs):
        offline_reconciled.set()

    async def _fake_server(**_kwargs):
        server_reconciled.set()

    async def _fake_user(**_kwargs):
        user_reconciled.set()

    cog = RotationCog(bot)
    try:
        with (
            patch("cogs.rotation.is_client_initialized", return_value=True),
            patch(
                "services.rotation.hooks.reconcile_offline_departures_for_bot",
                new=AsyncMock(side_effect=_fake_offline),
            ) as mock_offline,
            patch(
                "services.rotation.hooks.reconcile_server_config_update",
                new=AsyncMock(side_effect=_fake_server),
            ) as mock_server,
            patch(
                "services.rotation.hooks.reconcile_user_update_across_rotations",
                new=AsyncMock(side_effect=_fake_user),
            ) as mock_user,
        ):
            await cog.cog_load()
            assert cog.recompute_worker.is_running is True
            first_task = cog.recompute_worker._worker_task

            # Calling cog_load again keeps the existing live worker task.
            await cog.cog_load()
            assert cog.recompute_worker._worker_task is first_task

            # Startup offline departure reconciliation runs once the bot becomes ready.
            ready_event.set()
            await asyncio.wait_for(offline_reconciled.wait(), timeout=1.0)
            mock_offline.assert_awaited_once()

            # Global hook notifications flow through the live worker to both reconcilers.
            notify_rotation_server_config_updated(server_id=111)
            notify_rotation_user_updated(user_id=222, server_id=111)
            await asyncio.wait_for(server_reconciled.wait(), timeout=1.0)
            await asyncio.wait_for(user_reconciled.wait(), timeout=1.0)

            assert mock_server.await_args.kwargs["server_id"] == 111
            assert mock_user.await_args.kwargs["user_id"] == 222
            assert mock_user.await_args.kwargs["server_id"] == 111

            await cog.cog_unload()
            assert cog.recompute_worker.is_running is False

            # Global notifications are detached after unload.
            notify_rotation_user_updated(user_id=333, server_id=111)
            assert cog.recompute_worker.has_pending_work is False
    finally:
        await cog.cog_unload()
        clear_rotation_hook_listeners()
