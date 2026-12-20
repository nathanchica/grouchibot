from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord import app_commands
from discord.ext import commands

from cogs.time import TimeCog, setup
from tests.cogs.helpers import invoke_cog_command


async def test_setup_registers_time_cog_and_slash_command():
    bot = commands.Bot(command_prefix=commands.when_mentioned, intents=discord.Intents.none(), help_command=None)

    await setup(bot)

    cog = bot.get_cog("TimeCog")
    assert isinstance(cog, TimeCog)
    assert cog.bot is bot

    command = bot.tree.get_command("time")
    assert isinstance(command, app_commands.Command)
    assert command.description == "Displays the current UTC and local time."
    assert command.parameters == []


async def test_time_command_sends_utc_and_local_timestamp_embed():
    bot = MagicMock(spec=commands.Bot)
    cog = TimeCog(bot)
    interaction = MagicMock(spec=discord.Interaction)
    interaction.response = MagicMock()
    interaction.response.is_done = MagicMock(return_value=False)
    interaction.response.send_message = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    fixed_now = datetime(2026, 12, 3, 10, 30, 45, tzinfo=UTC)

    with patch("cogs.time.datetime") as mock_datetime:
        mock_datetime.now.return_value = fixed_now
        await invoke_cog_command(cog.time_command, cog, interaction)

    mock_datetime.now.assert_called_once_with(UTC)
    interaction.response.send_message.assert_awaited_once()
    interaction.followup.send.assert_not_awaited()
    assert interaction.response.send_message.await_args is not None
    assert interaction.response.send_message.await_args.args == ()
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.title == "🕒 Current Time"
    assert embed.color is not None and embed.color.value == 0x00FFFF
    assert embed.timestamp == fixed_now
    assert [(field.name, field.value, field.inline) for field in embed.fields] == [
        ("UTC Time", "`2026-12-03 10:30:45 UTC`", False),
        ("Your Local Time", f"<t:{int(fixed_now.timestamp())}:F>", False),
    ]
