from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

from cogs.server_config import ServerConfigCog, setup
from tests.cogs.helpers import invoke_cog_command


def _make_bot() -> MagicMock:
    return MagicMock(spec=commands.Bot)


async def test_setup_registers_server_config_cog_and_commands():
    bot = commands.Bot(command_prefix=commands.when_mentioned, intents=discord.Intents.none(), help_command=None)

    await setup(bot)

    cog = bot.get_cog("ServerConfigCog")
    assert isinstance(cog, ServerConfigCog)
    assert cog.bot is bot

    config_cmd = bot.get_command("config")
    assert isinstance(config_cmd, commands.Group)
    assert config_cmd.aliases == []
    assert config_cmd.invoke_without_command is True
    assert config_cmd.case_insensitive is True
    assert bot.get_command("settings") is None

    show_cmd = config_cmd.get_command("show")
    edit_cmd = config_cmd.get_command("edit")
    reset_cmd = config_cmd.get_command("reset")
    daily_cmd = config_cmd.get_command("dailylevelup")
    assert show_cmd is not None and show_cmd.aliases == ["view"]
    assert edit_cmd is not None and edit_cmd.aliases == ["ui"]
    assert reset_cmd is not None and reset_cmd.aliases == []
    assert isinstance(daily_cmd, commands.Group)
    assert daily_cmd.aliases == ["levelup"]
    assert daily_cmd.invoke_without_command is True
    assert daily_cmd.case_insensitive is True

    daily_show_cmd = daily_cmd.get_command("show")
    daily_edit_cmd = daily_cmd.get_command("edit")
    daily_reset_cmd = daily_cmd.get_command("reset")
    assert daily_show_cmd is not None and daily_show_cmd.aliases == ["view"]
    assert daily_edit_cmd is not None and daily_edit_cmd.aliases == ["ui"]
    assert daily_reset_cmd is not None and daily_reset_cmd.aliases == []

    watch_cmd = config_cmd.get_command("guildrosterwatch")
    assert isinstance(watch_cmd, commands.Group)
    assert watch_cmd.aliases == ["guildwatch"]
    assert watch_cmd.invoke_without_command is True
    assert watch_cmd.case_insensitive is True

    watch_show_cmd = watch_cmd.get_command("show")
    watch_edit_cmd = watch_cmd.get_command("edit")
    watch_reset_cmd = watch_cmd.get_command("reset")
    assert watch_show_cmd is not None and watch_show_cmd.aliases == ["view"]
    assert watch_edit_cmd is not None and watch_edit_cmd.aliases == ["ui"]
    assert watch_reset_cmd is not None and watch_reset_cmd.aliases == []


@pytest.mark.parametrize(
    ("method_name", "handler_attr", "uses_bot"),
    [
        ("config_group", "handle_server_config_usage", True),
        ("show_config", "handle_show_server_config", False),
        ("edit_config", "handle_edit_server_config", True),
        ("reset_config", "handle_reset_server_config", False),
        ("daily_levelup_group", "handle_daily_levelup_config_usage", True),
        ("show_daily_levelup_config", "handle_show_daily_levelup_config", False),
        ("edit_daily_levelup_config", "handle_edit_daily_levelup_config", True),
        ("reset_daily_levelup_config", "handle_reset_daily_levelup_config", False),
        ("guild_roster_watch_group", "handle_guild_roster_watch_config_usage", True),
        ("show_guild_roster_watch_config", "handle_show_guild_roster_watch_config", False),
        ("edit_guild_roster_watch_config", "handle_edit_guild_roster_watch_config", True),
        ("reset_guild_roster_watch_config", "handle_reset_guild_roster_watch_config", False),
    ],
)
async def test_config_commands_delegate_to_handlers(method_name: str, handler_attr: str, uses_bot: bool):
    bot = _make_bot()
    cog = ServerConfigCog(bot)
    context = MagicMock(spec=commands.Context)

    with patch(f"cogs.server_config.{handler_attr}", new=AsyncMock()) as mock_handler:
        await invoke_cog_command(getattr(cog, method_name), cog, context)

    expected_kwargs = {"bot": bot, "context": context} if uses_bot else {"context": context}
    mock_handler.assert_awaited_once_with(**expected_kwargs)
