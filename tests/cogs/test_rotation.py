from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord import app_commands
from discord.ext import commands

from cogs.rotation import RotationCog, _RotationChannelTransformer, setup
from services.party.types import ALLOWED_PARTY_CHANNEL_TYPES
from utils.interactions import SLASH_DEFER_POLICY_EXTRA_KEY, SlashDeferPolicy


def _make_bot() -> MagicMock:
    return MagicMock(spec=commands.Bot)


async def test_setup_registers_rotation_cog_slash_group_subgroup_and_policies():
    bot = commands.Bot(command_prefix=commands.when_mentioned, intents=discord.Intents.none(), help_command=None)

    await setup(bot)

    cog = bot.get_cog("RotationCog")
    assert isinstance(cog, RotationCog)
    assert cog.bot is bot
    assert {name for name, _ in cog.get_listeners()} == {
        "on_guild_channel_delete",
        "on_thread_delete",
        "on_raw_thread_delete",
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
