from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import discord
import pytest
from discord.ext import commands

from services.context import GuildContext, resolve_user_target_id
from utils.experimentation import FeatureFlag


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


def test_guild_context_validation_factories_and_with_now(monkeypatch: pytest.MonkeyPatch) -> None:
    db = MagicMock()
    bot = MagicMock(spec=commands.Bot)
    bot.db = db
    guild = MagicMock(spec=discord.Guild)
    guild.id = 111
    other_guild = MagicMock(spec=discord.Guild)
    other_guild.id = 222
    t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)

    with pytest.raises(TypeError, match="guild_id must be an int"):
        GuildContext(db=db, guild_id=True)
    with pytest.raises(TypeError, match="guild_id must be an int"):
        GuildContext(db=db, guild_id="111")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="does not match guild_id"):
        GuildContext(db=db, guild_id=111, guild=other_guild)

    from_guild = GuildContext.from_guild(db=db, guild=guild, bot=bot, now=t0)
    assert from_guild.db is db
    assert from_guild.guild_id == 111
    assert from_guild.server_id == "111"
    assert from_guild.guild is guild
    assert from_guild.bot is bot
    assert from_guild.now == t0

    later = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    updated = from_guild.with_now(now=later)
    assert updated.now == later
    assert from_guild.now == t0
    assert updated.guild_id == 111

    full_ix = SimpleNamespace(guild=guild, guild_id=111, client=bot)
    ix_ctx = GuildContext.from_interaction(db=db, interaction=full_ix)  # type: ignore[arg-type]
    assert ix_ctx.guild_id == 111
    assert ix_ctx.guild is guild
    assert ix_ctx.bot is bot

    explicit_bot = MagicMock(spec=commands.Bot)
    autocomplete_ix = SimpleNamespace(guild=None, guild_id=999, client=bot)
    ac_ctx = GuildContext.from_interaction(
        db=db,
        interaction=autocomplete_ix,  # type: ignore[arg-type]
        bot=explicit_bot,
        now=t0,
    )
    assert ac_ctx.guild_id == 999
    assert ac_ctx.guild is None
    assert ac_ctx.bot is explicit_bot
    assert ac_ctx.now == t0

    for bad_ix in (
        SimpleNamespace(guild=None, guild_id=None, client=bot),
        SimpleNamespace(guild=None, guild_id=True, client=bot),
    ):
        with pytest.raises(ValueError, match="guild or guild_id"):
            GuildContext.from_interaction(db=db, interaction=bad_ix)  # type: ignore[arg-type]

    cmd_ctx = SimpleNamespace(guild=guild, bot=bot)
    built_cmd = GuildContext.from_command(context=cmd_ctx)  # type: ignore[arg-type]
    assert built_cmd.db is db
    assert built_cmd.guild_id == 111
    assert built_cmd.guild is guild
    assert built_cmd.bot is bot

    override_db = MagicMock()
    db_only_cmd = SimpleNamespace(guild=guild, bot=None)
    built_override = GuildContext.from_command(
        context=db_only_cmd,  # type: ignore[arg-type]
        db=override_db,
        now=t0,
    )
    assert built_override.db is override_db
    assert built_override.bot is None
    assert built_override.now == t0

    with pytest.raises(ValueError, match=r"context\.guild is required"):
        GuildContext.from_command(context=SimpleNamespace(guild=None, bot=bot))  # type: ignore[arg-type]
    monkeypatch.setenv(FeatureFlag.USE_POSTGRES.value, "false")
    with pytest.raises(RuntimeError, match="Database handle is unavailable"):
        GuildContext.from_command(context=SimpleNamespace(guild=guild, bot=SimpleNamespace(db=None)))  # type: ignore[arg-type]


def test_guild_context_from_command_allows_none_db_when_postgres_enabled(monkeypatch: pytest.MonkeyPatch):
    guild = MagicMock(spec=discord.Guild)
    guild.id = 111
    pg_bot = SimpleNamespace(db=None)

    default_ctx = GuildContext.from_command(
        context=SimpleNamespace(guild=guild, bot=pg_bot),  # type: ignore[arg-type]
    )
    assert default_ctx.db is None
    assert default_ctx.guild_id == 111

    direct_ctx = GuildContext.from_command(
        context=SimpleNamespace(guild=guild, bot=pg_bot),  # type: ignore[arg-type]
        require_db=False,
    )
    assert direct_ctx.db is None
    assert direct_ctx.guild_id == 111

    monkeypatch.setenv(FeatureFlag.USE_POSTGRES.value, "true")
    ctx = GuildContext.from_command(context=SimpleNamespace(guild=guild, bot=pg_bot))  # type: ignore[arg-type]
    assert ctx.db is None
    assert ctx.guild_id == 111
    assert ctx.server_id == "111"
