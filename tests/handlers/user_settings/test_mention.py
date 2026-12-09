from unittest.mock import AsyncMock, MagicMock

import discord
from discord.ext import commands

from data.metrics.constants import MetricOutcome
from handlers.common import get_command_metric_outcome, is_mention_command_succeeded
from handlers.user_settings.mention import handle_mention_settings
from utils.constants import GUILD_ONLY_ERROR
from views.user_settings.formatting import format_mention_settings_redirect_message


def _make_context(*, in_guild: bool = True, reply_fails: bool = False) -> MagicMock:
    context = MagicMock(spec=commands.Context)
    author = MagicMock(spec=discord.Member)
    author.id = 222
    context.author = author
    if in_guild:
        guild = MagicMock(spec=discord.Guild)
        guild.id = 111
        context.guild = guild
    else:
        context.guild = None
    context.channel = MagicMock(spec=discord.TextChannel)
    context.channel.id = 555
    if reply_fails:
        context.reply = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "fail"))
    else:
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


async def test_handle_mention_settings_rejects_dm():
    dm_context = _make_context(in_guild=False)

    await handle_mention_settings(context=dm_context)

    args, _ = _assert_non_pinging_reply(dm_context)
    assert args == (GUILD_ONLY_ERROR,)
    assert get_command_metric_outcome(target=dm_context) is MetricOutcome.REJECTED
    assert is_mention_command_succeeded(context=dm_context) is False


async def test_handle_mention_settings_redirects_to_slash_commands_and_tracks_delivery():
    guild_context = _make_context(in_guild=True)

    await handle_mention_settings(context=guild_context)

    args, _ = _assert_non_pinging_reply(guild_context)
    assert args == (format_mention_settings_redirect_message(),)
    assert get_command_metric_outcome(target=guild_context) is None
    assert is_mention_command_succeeded(context=guild_context) is True

    undelivered_context = _make_context(in_guild=True, reply_fails=True)
    await handle_mention_settings(context=undelivered_context)
    assert get_command_metric_outcome(target=undelivered_context) is MetricOutcome.ERROR
    assert is_mention_command_succeeded(context=undelivered_context) is False
