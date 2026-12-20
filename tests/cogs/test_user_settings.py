from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord import app_commands
from discord.ext import commands

from cogs.server_config import ServerConfigCog
from cogs.server_config import setup as setup_config
from cogs.user_settings import UserSettingsCog, setup
from tests.cogs.helpers import invoke_cog_command


def _make_bot() -> MagicMock:
    return MagicMock(spec=commands.Bot)


async def test_setup_registers_user_settings_cog_slash_group_autocomplete_and_mention_command():
    bot = commands.Bot(command_prefix=commands.when_mentioned, intents=discord.Intents.none(), help_command=None)

    await setup(bot)

    cog = bot.get_cog("UserSettingsCog")
    assert isinstance(cog, UserSettingsCog)
    assert cog.bot is bot

    slash_group = bot.tree.get_command("settings")
    assert isinstance(slash_group, app_commands.Group)
    assert slash_group.guild_only is True
    assert {cmd.name for cmd in slash_group.commands} == {"view", "timezone"}

    view_cmd = slash_group.get_command("view")
    assert isinstance(view_cmd, app_commands.Command)
    assert view_cmd.parameters == []

    tz_cmd = slash_group.get_command("timezone")
    assert isinstance(tz_cmd, app_commands.Command)
    assert [(p.name, p.required, p.type) for p in tz_cmd.parameters] == [
        ("timezone", True, discord.AppCommandOptionType.string),
    ]
    assert tz_cmd._params["timezone"].autocomplete is cog._autocomplete_timezone.__func__

    settings_cmd = bot.get_command("settings")
    assert isinstance(settings_cmd, commands.Command)
    assert not isinstance(settings_cmd, commands.Group)
    assert settings_cmd.aliases == []


async def test_config_and_user_settings_cogs_coregister_without_alias_conflict():
    bot = commands.Bot(command_prefix=commands.when_mentioned, intents=discord.Intents.none(), help_command=None)

    await setup_config(bot)
    await setup(bot)

    assert isinstance(bot.get_cog("ServerConfigCog"), ServerConfigCog)
    assert isinstance(bot.get_cog("UserSettingsCog"), UserSettingsCog)

    config_cmd = bot.get_command("config")
    settings_cmd = bot.get_command("settings")
    assert isinstance(config_cmd, commands.Group)
    assert isinstance(settings_cmd, commands.Command)
    assert config_cmd is not settings_cmd
    assert config_cmd.aliases == []


async def test_user_settings_cog_delegates_to_handlers():
    bot = _make_bot()
    cog = UserSettingsCog(bot)
    interaction = MagicMock(spec=discord.Interaction)
    context = MagicMock(spec=commands.Context)
    autocomplete_choices = [app_commands.Choice(name="UTC", value="UTC")]

    with patch("cogs.user_settings.handle_slash_settings_view", new=AsyncMock()) as mock_view:
        await invoke_cog_command(cog.view_settings_slash, cog, interaction)
    mock_view.assert_awaited_once_with(interaction=interaction)

    with patch("cogs.user_settings.handle_slash_settings_timezone", new=AsyncMock()) as mock_tz:
        await invoke_cog_command(cog.timezone_settings_slash, cog, interaction, timezone="PST")
    mock_tz.assert_awaited_once_with(interaction=interaction, timezone="PST")

    with patch(
        "cogs.user_settings.handle_slash_settings_timezone_autocomplete",
        new=AsyncMock(return_value=autocomplete_choices),
    ) as mock_ac:
        returned = await cog._autocomplete_timezone(interaction, "tok")
    assert returned == autocomplete_choices
    mock_ac.assert_awaited_once_with(interaction=interaction, current="tok")

    with patch("cogs.user_settings.handle_mention_settings", new=AsyncMock()) as mock_mention:
        await invoke_cog_command(cog.settings_mention, cog, context)
        await invoke_cog_command(cog.settings_mention, cog, context, args="timezone PST")
    assert mock_mention.await_count == 2
    assert mock_mention.await_args_list[0].kwargs == {"context": context}
    assert mock_mention.await_args_list[1].kwargs == {"context": context}
