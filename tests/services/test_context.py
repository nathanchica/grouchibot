from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import discord
import pytest
from discord.ext import commands

from services.context import GuildContext, resolve_user_target_id


def test_resolve_user_target_id_accepts_member_user_and_int_and_rejects_invalid() -> None:
    member = MagicMock(spec=discord.Member)
    member.id = 123
    user = MagicMock(spec=discord.User)
    user.id = 456

    assert resolve_user_target_id(target=member) == 123
    assert resolve_user_target_id(target=user) == 456
    assert resolve_user_target_id(target=789) == 789
    assert resolve_user_target_id(target=SimpleNamespace(id=321)) == 321  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="not bool"):
        resolve_user_target_id(target=True)

    for bad in ("123", SimpleNamespace(id="123"), SimpleNamespace(id=True), object()):
        with pytest.raises(TypeError, match=r"discord\.User"):
            resolve_user_target_id(target=bad)  # type: ignore[arg-type]


def test_guild_context_validation_factories_and_with_curr_time() -> None:
    bot = MagicMock(spec=commands.Bot)
    guild = MagicMock(spec=discord.Guild)
    guild.id = 111
    other_guild = MagicMock(spec=discord.Guild)
    other_guild.id = 222
    t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)

    bad_guild_ids: tuple[Any, ...] = (True, "111", 1.5, float("nan"), None)
    for bad_guild_id in bad_guild_ids:
        with pytest.raises(TypeError, match="guild_id must be an int"):
            GuildContext(guild_id=bad_guild_id)
    with pytest.raises(ValueError, match="does not match guild_id"):
        GuildContext(guild_id=111, guild=other_guild)

    from_guild = GuildContext.from_guild(guild=guild, bot=bot, curr_time=t0)
    assert from_guild.guild_id == 111
    assert from_guild.guild is guild
    assert from_guild.bot is bot
    assert from_guild.curr_time == t0

    later = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    updated = from_guild.with_curr_time(curr_time=later)
    assert updated.curr_time == later
    assert from_guild.curr_time == t0
    assert updated.guild_id == 111

    full_ix = SimpleNamespace(guild=guild, guild_id=111, client=bot)
    ix_ctx = GuildContext.from_interaction(interaction=full_ix)  # type: ignore[arg-type]
    assert ix_ctx.guild_id == 111
    assert ix_ctx.guild is guild
    assert ix_ctx.bot is bot

    explicit_bot = MagicMock(spec=commands.Bot)
    autocomplete_ix = SimpleNamespace(guild=None, guild_id=999, client=bot)
    ac_ctx = GuildContext.from_interaction(
        interaction=autocomplete_ix,  # type: ignore[arg-type]
        bot=explicit_bot,
        curr_time=t0,
    )
    assert ac_ctx.guild_id == 999
    assert ac_ctx.guild is None
    assert ac_ctx.bot is explicit_bot
    assert ac_ctx.curr_time == t0

    for bad_ix in (
        SimpleNamespace(guild=None, guild_id=None, client=bot),
        SimpleNamespace(guild=None, guild_id=True, client=bot),
    ):
        with pytest.raises(ValueError, match="guild or guild_id"):
            GuildContext.from_interaction(interaction=bad_ix)  # type: ignore[arg-type]

    cmd_ctx = SimpleNamespace(guild=guild, bot=bot)
    built_cmd = GuildContext.from_command(context=cmd_ctx)  # type: ignore[arg-type]
    assert built_cmd.guild_id == 111
    assert built_cmd.guild is guild
    assert built_cmd.bot is bot

    minimal_cmd = SimpleNamespace(guild=guild, bot=None)
    built_minimal = GuildContext.from_command(context=minimal_cmd, curr_time=t0)  # type: ignore[arg-type]
    assert built_minimal.guild_id == 111
    assert built_minimal.bot is None
    assert built_minimal.curr_time == t0

    with pytest.raises(ValueError, match=r"context\.guild is required"):
        GuildContext.from_command(context=SimpleNamespace(guild=None, bot=bot))  # type: ignore[arg-type]


def test_guild_context_resolve_guild() -> None:
    guild = MagicMock(spec=discord.Guild)
    guild.id = 111
    bot = MagicMock(spec=commands.Bot)
    bot.get_guild = MagicMock(return_value=guild)

    # Direct guild on context returns immediately without consulting bot.
    direct_ctx = GuildContext(guild_id=111, guild=guild, bot=bot)
    assert direct_ctx.resolve_guild() is guild
    bot.get_guild.assert_not_called()

    # Missing guild falls back to bot.get_guild(guild_id).
    bot_ctx = GuildContext(guild_id=111, guild=None, bot=bot)
    assert bot_ctx.resolve_guild() is guild
    bot.get_guild.assert_called_once_with(111)

    # Neither guild nor bot returns None.
    empty_ctx = GuildContext(guild_id=111, guild=None, bot=None)
    assert empty_ctx.resolve_guild() is None
