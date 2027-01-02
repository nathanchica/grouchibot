from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from domain.server_config.constants import DEFAULT_EMBED_COLOR
from views.context import ViewContext, ViewContextMixin


def test_view_context_factories_backfill_and_to_guild_context() -> None:
    bot = MagicMock()
    guild = SimpleNamespace(id=111)
    user = SimpleNamespace(id=222)

    bad_author_ids: tuple[Any, ...] = (True, "222", 2.5, float("nan"), None)
    for bad_author_id in bad_author_ids:
        with pytest.raises(TypeError, match="author_id must be an int"):
            ViewContext(author_id=bad_author_id)

    ix = SimpleNamespace(guild=guild, user=user, client=bot)
    from_ix = ViewContext.from_interaction(interaction=ix, embed_color=0xABCDEF)  # type: ignore[arg-type]
    assert from_ix.author_id == 222
    assert from_ix.embed_color == 0xABCDEF
    assert from_ix.guild is guild
    assert from_ix.bot is bot

    cmd = SimpleNamespace(guild=guild, author=user, bot=bot)
    from_cmd = ViewContext.from_command(context=cmd)  # type: ignore[arg-type]
    assert from_cmd.author_id == 222
    assert from_cmd.embed_color == DEFAULT_EMBED_COLOR.hex_value
    assert from_cmd.guild is guild
    assert from_cmd.bot is bot

    from_cmd_minimal = ViewContext.from_command(
        context=SimpleNamespace(guild=None, author=user, bot=None),  # type: ignore[arg-type]
    )
    assert from_cmd_minimal.guild is None

    unset_ctx = ViewContext(author_id=222)
    with pytest.raises(ValueError, match="guild is required"):
        unset_ctx.to_guild_context()

    refreshed = unset_ctx.with_interaction(interaction=ix)  # type: ignore[arg-type]
    assert refreshed.guild is guild
    assert refreshed.bot is bot
    assert refreshed.with_interaction(interaction=ix) is refreshed  # type: ignore[arg-type]

    new_guild = SimpleNamespace(id=111)
    other_bot = MagicMock()
    populated_ix = SimpleNamespace(guild=new_guild, user=user, client=other_bot)
    updated = from_ix.with_interaction(interaction=populated_ix)  # type: ignore[arg-type]
    assert updated.guild is new_guild
    assert updated.bot is bot

    guildless_ix = SimpleNamespace(guild=None, user=user, client=other_bot)
    assert from_ix.with_interaction(interaction=guildless_ix) is from_ix  # type: ignore[arg-type]
    backfilled_bot = ViewContext(author_id=222, guild=guild).with_interaction(interaction=guildless_ix)  # type: ignore[arg-type]
    assert backfilled_bot.guild is guild
    assert backfilled_bot.bot is other_bot

    t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    guild_ctx = unset_ctx.to_guild_context(interaction=ix, curr_time=t0)  # type: ignore[arg-type]
    assert guild_ctx.guild_id == 111
    assert guild_ctx.guild is guild
    assert guild_ctx.bot is bot
    assert guild_ctx.curr_time == t0

    class _DummyView(ViewContextMixin):
        def __init__(self, *, view_ctx: ViewContext) -> None:
            self.view_ctx = view_ctx

    dummy = _DummyView(view_ctx=from_ix)
    assert dummy.author_id == 222
    assert dummy.embed_color == 0xABCDEF
    assert dummy.guild is guild
    assert dummy.bot is bot

    sync_dummy = _DummyView(view_ctx=ViewContext(author_id=222, embed_color=0xABCDEF))
    synced_ctx = sync_dummy.sync_guild_context(interaction=ix, curr_time=t0)  # type: ignore[arg-type]
    assert sync_dummy.guild is guild
    assert sync_dummy.bot is bot
    assert synced_ctx.guild_id == 111
    assert synced_ctx.guild is guild
    assert synced_ctx.bot is bot
    assert synced_ctx.curr_time == t0

    resynced_ctx = sync_dummy.sync_guild_context(interaction=populated_ix)  # type: ignore[arg-type]
    assert sync_dummy.guild is new_guild
    assert sync_dummy.bot is bot
    assert resynced_ctx.guild is new_guild
    assert resynced_ctx.bot is bot
