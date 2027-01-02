import asyncio
import importlib
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from cogs.help import HelpCog, setup
from command_docs.help import HELP_COMMAND_DOCS
from core.bot import GrouchiBot
from domain.server_config.constants import EmbedColor
from tests.cogs.helpers import invoke_cog_command


def _make_bot() -> MagicMock:
    return MagicMock(spec=commands.Bot)


async def test_setup_registers_help_cog_and_command():
    bot = commands.Bot(command_prefix=commands.when_mentioned, intents=discord.Intents.none(), help_command=None)

    await setup(bot)

    cog = bot.get_cog("HelpCog")
    assert isinstance(cog, HelpCog)
    assert cog.bot is bot

    help_cmd = bot.get_command("help")
    assert isinstance(help_cmd, commands.Command)
    assert not isinstance(help_cmd, commands.Group)
    assert help_cmd.aliases == []


async def test_help_command_delegates_to_handler():
    bot = _make_bot()
    cog = HelpCog(bot)
    context = MagicMock(spec=commands.Context)

    with patch("cogs.help.handle_help", new=AsyncMock()) as mock_handler:
        await invoke_cog_command(cog.help_command, cog, context)

    mock_handler.assert_awaited_once_with(bot=bot, context=context)


async def test_help_command_docs_cover_all_registered_top_level_mention_commands():
    bot = GrouchiBot(connect_db=False)
    cogs_dir = Path(__file__).resolve().parents[2] / "cogs"
    for path in sorted(cogs_dir.glob("*.py")):
        if not path.name.startswith("_"):
            module = importlib.import_module(f"cogs.{path.stem}")
            await module.setup(bot)

    registered_names = {command.name for command in bot.commands if not command.hidden}
    documented_names = {child.name for child in HELP_COMMAND_DOCS.children}

    assert documented_names == registered_names


async def test_process_commands_dispatches_help_for_non_admin_user():
    bot = GrouchiBot(connect_db=False)
    bot.loop = asyncio.get_running_loop()
    await setup(bot)

    fake_bot_user = MagicMock(id=777777777777777777)
    bot._connection.user = fake_bot_user

    guild = MagicMock(spec=discord.Guild)
    guild.id = 111
    guild.me = MagicMock(spec=discord.Member)
    guild.me.display_name = "grouchibot"

    member = MagicMock(spec=discord.Member)
    member.id = 222
    member.bot = False
    member.roles = []
    member.guild_permissions = discord.Permissions.none()

    message = MagicMock(spec=discord.Message)
    message.content = f"<@{fake_bot_user.id}> help"
    message.author = member
    message.guild = guild
    message.channel = MagicMock(spec=discord.TextChannel)
    message.attachments = []
    message.created_at = datetime.now(UTC)
    message._state = bot._connection

    with (
        patch("core.bot.check_user_restriction", new=AsyncMock(return_value=None)),
        patch("handlers.common.get_embed_color", new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value)),
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        await bot.process_commands(message)
        await asyncio.sleep(0)

    mock_reply.assert_awaited_once()
    assert mock_reply.await_args is not None
    assert mock_reply.await_args.args == ()
    embed = mock_reply.await_args.kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.title == "help"
    assert embed.color is not None and embed.color.value == EmbedColor.BLURPLE.hex_value
    assert [field.name for field in embed.fields] == [
        "@grouchibot",
        "@grouchibot fame",
        "@grouchibot defame",
        "@grouchibot config",
        "@grouchibot profile",
        "@grouchibot timeout",
        "@grouchibot party [p]",
        "@grouchibot settings",
        "@grouchibot characters [chars]",
        "@grouchibot who [is] <character_name>",
        "@grouchibot availability [avail]",
        "@grouchibot help",
    ]
