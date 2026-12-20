from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

from cogs.boom import BoomCog, setup
from tests.cogs.helpers import invoke_cog_command


def _make_bot() -> MagicMock:
    return MagicMock(spec=commands.Bot)


async def test_setup_registers_hidden_boom_cog_without_slash_commands():
    bot = commands.Bot(command_prefix=commands.when_mentioned, intents=discord.Intents.none(), help_command=None)

    await setup(bot)

    cog = bot.get_cog("BoomCog")
    assert isinstance(cog, BoomCog)
    assert cog.bot is bot

    boom_cmd = bot.get_command("boom")
    assert isinstance(boom_cmd, commands.Command)
    assert not isinstance(boom_cmd, commands.Group)
    assert boom_cmd.hidden is True
    assert boom_cmd.aliases == []
    assert bot.tree.get_commands() == []


@pytest.mark.parametrize("args", [None, "<@123>"])
async def test_boom_command_delegates_to_handler(args: str | None):
    bot = _make_bot()
    cog = BoomCog(bot)
    context = MagicMock(spec=commands.Context)

    with patch("cogs.boom.handle_boom", new=AsyncMock()) as mock_handler:
        kwargs = {} if args is None else {"args": args}
        await invoke_cog_command(cog.boom_command, cog, context, **kwargs)

    mock_handler.assert_awaited_once_with(context=context, args=args)
