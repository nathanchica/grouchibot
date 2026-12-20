from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord import app_commands
from discord.ext import commands

from cogs.availability import AvailabilityCog, setup
from services.availability.types import AvailabilityClearScope
from tests.cogs.helpers import invoke_cog_command


def _make_bot() -> MagicMock:
    return MagicMock(spec=commands.Bot)


async def test_setup_registers_availability_cog_slash_group_and_mention_group() -> None:
    bot = commands.Bot(command_prefix=commands.when_mentioned, intents=discord.Intents.none(), help_command=None)

    await setup(bot)

    cog = bot.get_cog("AvailabilityCog")
    assert isinstance(cog, AvailabilityCog)
    assert cog.bot is bot
    assert not hasattr(cog, "sweep_expired_overrides")

    slash_group = bot.tree.get_command("availability")
    assert isinstance(slash_group, app_commands.Group)
    assert slash_group.guild_only is True
    assert {cmd.name for cmd in slash_group.commands} == {"view", "edit", "special", "clear", "pause", "unpause"}

    view_cmd = slash_group.get_command("view")
    assert isinstance(view_cmd, app_commands.Command)
    assert [(p.name, p.required, p.type) for p in view_cmd.parameters] == [
        ("user", False, discord.AppCommandOptionType.user),
        ("public", False, discord.AppCommandOptionType.boolean),
    ]
    assert isinstance(view_cmd._params["user"]._annotation, app_commands.transformers.MemberTransformer)

    edit_cmd = slash_group.get_command("edit")
    assert isinstance(edit_cmd, app_commands.Command)
    assert edit_cmd.parameters == []

    clear_cmd = slash_group.get_command("clear")
    assert isinstance(clear_cmd, app_commands.Command)
    assert [(p.name, p.required, p.type) for p in clear_cmd.parameters] == [
        ("scope", False, discord.AppCommandOptionType.string),
    ]
    assert [choice.value for choice in clear_cmd._params["scope"].choices] == ["all", "weekly", "special"]

    special_cmd = slash_group.get_command("special")
    assert isinstance(special_cmd, app_commands.Command)
    assert special_cmd.parameters == []
    assert special_cmd.description == "Edit all of your active special hours and days off"

    pause_cmd = slash_group.get_command("pause")
    assert isinstance(pause_cmd, app_commands.Command)
    assert [(p.name, p.required, p.type) for p in pause_cmd.parameters] == [
        ("user", False, discord.AppCommandOptionType.user),
    ]
    assert isinstance(pause_cmd._params["user"]._annotation, app_commands.transformers.MemberTransformer)

    unpause_cmd = slash_group.get_command("unpause")
    assert isinstance(unpause_cmd, app_commands.Command)
    assert [(p.name, p.required, p.type) for p in unpause_cmd.parameters] == [
        ("user", False, discord.AppCommandOptionType.user),
    ]
    assert isinstance(unpause_cmd._params["user"]._annotation, app_commands.transformers.MemberTransformer)

    mention_cmd = bot.get_command("availability")
    assert isinstance(mention_cmd, commands.Group)
    assert mention_cmd.aliases == ["avail"]
    assert bot.get_command("avail") is mention_cmd
    assert mention_cmd.invoke_without_command is True
    assert mention_cmd.case_insensitive is True
    assert mention_cmd.commands == set()


async def test_availability_cog_delegates_to_handlers() -> None:
    bot = _make_bot()
    cog = AvailabilityCog(bot)
    interaction = MagicMock(spec=discord.Interaction)
    member = MagicMock(spec=discord.Member)
    context = MagicMock(spec=commands.Context)

    with patch("cogs.availability.handle_slash_availability_view", new=AsyncMock()) as mock_view:
        await invoke_cog_command(cog.view_availability_slash, cog, interaction, user=member, public=True)
    mock_view.assert_awaited_once_with(interaction=interaction, user=member, public=True)

    with patch("cogs.availability.handle_slash_availability_edit", new=AsyncMock()) as mock_edit:
        await invoke_cog_command(cog.edit_availability_slash, cog, interaction)
    mock_edit.assert_awaited_once_with(interaction=interaction)

    with patch("cogs.availability.handle_slash_availability_special", new=AsyncMock()) as mock_special:
        await invoke_cog_command(cog.special_availability_slash, cog, interaction)
    mock_special.assert_awaited_once_with(interaction=interaction)

    scope_choice = app_commands.Choice(name="Weekly schedule only", value="weekly")
    with patch("cogs.availability.handle_slash_availability_clear", new=AsyncMock()) as mock_clear:
        await invoke_cog_command(cog.clear_availability_slash, cog, interaction, scope=scope_choice)
        await invoke_cog_command(cog.clear_availability_slash, cog, interaction)
    assert mock_clear.await_count == 2
    assert mock_clear.await_args_list[0].kwargs == {"interaction": interaction, "scope": "weekly"}
    assert mock_clear.await_args_list[1].kwargs == {
        "interaction": interaction,
        "scope": AvailabilityClearScope.ALL,
    }

    with patch("cogs.availability.handle_slash_availability_pause", new=AsyncMock()) as mock_pause:
        await invoke_cog_command(cog.pause_availability_slash, cog, interaction, user=member)
    mock_pause.assert_awaited_once_with(interaction=interaction, user=member)

    with patch("cogs.availability.handle_slash_availability_unpause", new=AsyncMock()) as mock_unpause:
        await invoke_cog_command(cog.unpause_availability_slash, cog, interaction, user=member)
    mock_unpause.assert_awaited_once_with(interaction=interaction, user=member)

    with patch("cogs.availability.handle_mention_availability", new=AsyncMock()) as mock_mention:
        await invoke_cog_command(cog.availability_group, cog, context, args="view")
    mock_mention.assert_awaited_once_with(bot=bot, context=context, args="view")
