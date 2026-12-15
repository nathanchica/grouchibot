from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from command_docs.help import HELP_COMMAND_DOCS
from data.server_config.constants import DEFAULT_EMBED_COLOR, EmbedColor
from handlers.common import is_mention_command_succeeded
from handlers.help import handle_help


def _make_bot(*, display_name: str = "grouchibot") -> MagicMock:
    bot = MagicMock(spec=commands.Bot)
    bot.user = MagicMock(spec=discord.ClientUser)
    bot.user.display_name = display_name
    return bot


def _make_context(*, in_guild: bool = True, display_name: str = "grouchibot") -> MagicMock:
    context = MagicMock(spec=commands.Context)
    context.author = MagicMock(spec=discord.Member)
    context.author.id = 222
    context.author.guild_permissions = discord.Permissions.none()
    context.author.roles = []
    if in_guild:
        context.guild = MagicMock(spec=discord.Guild)
        context.guild.id = 111
        context.guild.me = MagicMock(spec=discord.Member)
        context.guild.me.display_name = display_name
    else:
        context.guild = None
    context.reply = AsyncMock(return_value=MagicMock(spec=discord.Message))
    return context


def _assert_non_pinging_reply(context: MagicMock) -> tuple[tuple[object, ...], dict[str, object]]:
    context.reply.assert_awaited_once()
    args, kwargs = context.reply.await_args
    assert kwargs["mention_author"] is False
    allowed = kwargs["allowed_mentions"]
    assert isinstance(allowed, discord.AllowedMentions)
    assert not allowed.everyone
    assert not allowed.users
    assert not allowed.roles
    return args, kwargs


async def test_handle_help_delegates_to_reply_mention_usage():
    bot = _make_bot()
    context = _make_context()

    with patch("handlers.help.reply_mention_usage", new=AsyncMock()) as mock_usage:
        await handle_help(bot=bot, context=context)

    mock_usage.assert_awaited_once_with(
        bot=bot,
        context=context,
        doc=HELP_COMMAND_DOCS,
    )


async def test_handle_help_shows_all_top_level_commands_without_permission_filtering():
    bot = _make_bot(display_name="GlobalGrouchi")
    guild_context = _make_context(in_guild=True, display_name="ServerGrouchi")

    with patch("handlers.common.get_embed_color", new=AsyncMock(return_value=EmbedColor.GOLD.hex_value)):
        await handle_help(bot=bot, context=guild_context)

    args, kwargs = _assert_non_pinging_reply(guild_context)
    assert args == ()
    embed = kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.title == "help"
    assert embed.description == HELP_COMMAND_DOCS.summary
    assert embed.color is not None and embed.color.value == EmbedColor.GOLD.hex_value
    assert len(embed.fields) <= 25
    assert all(len(field.name) <= 256 and len(field.value) <= 1024 for field in embed.fields)
    assert len(embed) <= 6000

    assert embed.fields[0].name == "@ServerGrouchi"
    assert embed.fields[0].value.startswith("```\n@ServerGrouchi\n")
    assert [(field.name, field.value) for field in embed.fields[1:]] == [
        ("@ServerGrouchi fame", HELP_COMMAND_DOCS.get_child(name="fame").summary),
        ("@ServerGrouchi defame", HELP_COMMAND_DOCS.get_child(name="defame").summary),
        ("@ServerGrouchi config", HELP_COMMAND_DOCS.get_child(name="config").summary),
        ("@ServerGrouchi profile", HELP_COMMAND_DOCS.get_child(name="profile").summary),
        ("@ServerGrouchi timeout", HELP_COMMAND_DOCS.get_child(name="timeout").summary),
        ("@ServerGrouchi party [p]", HELP_COMMAND_DOCS.get_child(name="party").summary),
        ("@ServerGrouchi settings", HELP_COMMAND_DOCS.get_child(name="settings").summary),
        ("@ServerGrouchi characters [chars]", HELP_COMMAND_DOCS.get_child(name="characters").summary),
        ("@ServerGrouchi availability [avail]", HELP_COMMAND_DOCS.get_child(name="availability").summary),
        ("@ServerGrouchi help", HELP_COMMAND_DOCS.get_child(name="help").summary),
    ]


async def test_handle_help_works_in_dm():
    bot = _make_bot(display_name="GlobalGrouchi")
    dm_context = _make_context(in_guild=False)

    await handle_help(bot=bot, context=dm_context)

    args, kwargs = _assert_non_pinging_reply(dm_context)
    assert args == ()
    embed = kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.color is not None and embed.color.value == DEFAULT_EMBED_COLOR.hex_value
    assert embed.fields[0].name == "@GlobalGrouchi"
    assert embed.fields[1].name == "@GlobalGrouchi fame"
    assert is_mention_command_succeeded(context=dm_context) is True

    failed_context = _make_context(in_guild=False)
    with patch("handlers.help.reply_mention_usage", new=AsyncMock(return_value=None)):
        await handle_help(bot=bot, context=failed_context)
    assert is_mention_command_succeeded(context=failed_context) is False
