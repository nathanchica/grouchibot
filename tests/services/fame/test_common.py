import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from domain.errors import CommonErrorCode
from domain.fame.constants import DEFAULT_FAME_JOIN_EMOJI, FameSource
from domain.fame.errors import FameError, FameErrorCode, FameErrorContext
from domain.fame.models import (
    MENTION_DROP_FAME,
    MENTION_RAISE_FAME,
    SLASH_DROP_FAME,
    SLASH_RAISE_FAME,
    FameProfileSummary,
    UserFameTotalEntry,
    UserFameTotalsPage,
)
from domain.fame.rules import validate_fame_target
from domain.server_config.constants import EmbedColor
from services.context import GuildContext
from services.fame.common import (
    FameBoardLoadResult,
    ResolvedFameReactionEmoji,
    get_user_fame_summary,
    load_server_fame_board,
    load_server_fame_board_page,
    persist_fame_message_safely,
    resolve_fame_join_emoji,
)
from utils.user import ResolvedUserProfile


def test_validate_fame_target():
    validate_fame_target(actor_id=1, target_id=2, target_is_bot=False)
    validate_fame_target(actor_id=1, target_id=1, target_is_bot=False, allow_self=True, action="set")

    with pytest.raises(FameError) as self_exc:
        validate_fame_target(actor_id=1, target_id=1, target_is_bot=False, action="drop")
    assert self_exc.value.code is FameErrorCode.SELF_FAME
    assert self_exc.value.context.action == "drop"

    with pytest.raises(FameError) as bot_exc:
        validate_fame_target(
            actor_id=1,
            target_id=2,
            target_is_bot=True,
            target_is_system=True,
            action="raise",
        )
    assert bot_exc.value.code is FameErrorCode.BOT_TARGET
    assert bot_exc.value.context.action == "raise"
    assert bot_exc.value.context.is_system is False

    with pytest.raises(FameError) as sys_exc:
        validate_fame_target(
            actor_id=1,
            target_id=2,
            target_is_bot=False,
            target_is_system=True,
            action="set",
        )
    assert sys_exc.value.code is FameErrorCode.BOT_TARGET
    assert sys_exc.value.context.action == "set"
    assert sys_exc.value.context.is_system is True


async def test_resolve_fame_join_emoji_fallbacks_and_custom_emoji(caplog: pytest.LogCaptureFixture):
    guild = MagicMock(spec=discord.Guild)
    guild.id = 111
    custom_emoji = MagicMock(spec=discord.Emoji)
    custom_emoji.id = 777
    custom_emoji.available = True
    custom_emoji.__str__ = MagicMock(return_value="<:plusfame:777>")
    unavailable_emoji = MagicMock(spec=discord.Emoji)
    unavailable_emoji.id = 888
    unavailable_emoji.available = False
    guild.get_emoji = MagicMock(side_effect=lambda eid: {777: custom_emoji, 888: unavailable_emoji}.get(eid))

    ctx = GuildContext(guild_id=111, guild=guild)
    default_expected = ResolvedFameReactionEmoji(
        reaction_emoji=DEFAULT_FAME_JOIN_EMOJI,
        emoji_display=DEFAULT_FAME_JOIN_EMOJI,
        react_arg=DEFAULT_FAME_JOIN_EMOJI,
    )

    with (
        caplog.at_level(logging.WARNING),
        patch("services.fame.common.get_server_config", new=AsyncMock(side_effect=RuntimeError("db down"))),
    ):
        assert await resolve_fame_join_emoji(ctx=ctx) == default_expected
    assert "falling back to 👍" in caplog.text

    with patch(
        "services.fame.common.get_server_config", new=AsyncMock(return_value=SimpleNamespace(fame_emoji_id=None))
    ):
        assert await resolve_fame_join_emoji(ctx=ctx) == default_expected

    with patch(
        "services.fame.common.get_server_config", new=AsyncMock(return_value=SimpleNamespace(fame_emoji_id="⭐"))
    ):
        assert await resolve_fame_join_emoji(ctx=ctx) == ResolvedFameReactionEmoji(
            reaction_emoji="⭐",
            emoji_display="⭐",
            react_arg="⭐",
        )

    with patch(
        "services.fame.common.get_server_config", new=AsyncMock(return_value=SimpleNamespace(fame_emoji_id="777"))
    ):
        resolved_custom = await resolve_fame_join_emoji(ctx=ctx)
    assert resolved_custom.reaction_emoji == "777"
    assert resolved_custom.emoji_display == "<:plusfame:777>"
    assert resolved_custom.react_arg is custom_emoji

    # Falls back to bot.get_guild(ctx.guild_id) when ctx.guild is None
    bot = MagicMock(spec=discord.Client)
    bot.get_guild = MagicMock(return_value=guild)
    guildless_ctx = GuildContext(guild_id=111, guild=None, bot=bot)
    with patch(
        "services.fame.common.get_server_config", new=AsyncMock(return_value=SimpleNamespace(fame_emoji_id="777"))
    ):
        resolved_via_bot = await resolve_fame_join_emoji(ctx=guildless_ctx)
    assert resolved_via_bot == resolved_custom
    bot.get_guild.assert_called_once_with(111)

    # Unavailable or missing custom emoji falls back to 👍
    with patch(
        "services.fame.common.get_server_config", new=AsyncMock(return_value=SimpleNamespace(fame_emoji_id="888"))
    ):
        assert await resolve_fame_join_emoji(ctx=ctx) == default_expected
    with patch(
        "services.fame.common.get_server_config", new=AsyncMock(return_value=SimpleNamespace(fame_emoji_id="999"))
    ):
        assert await resolve_fame_join_emoji(ctx=ctx) == default_expected


async def test_persist_fame_message_safely_success_and_error_fallback(caplog: pytest.LogCaptureFixture):
    curr_time = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    ctx = GuildContext(guild_id=111, curr_time=curr_time)

    with patch("services.fame.common.create_fame_message", new=AsyncMock(return_value=MagicMock())) as mock_create:
        ok = await persist_fame_message_safely(
            ctx=ctx,
            message_id=999,
            reply_message_id=1001,
            channel_id=555,
            actor_id=222,
            target_ids=[333, 444],
            reaction_emoji="👍",
            emoji_display="👍",
        )

    assert ok is True
    mock_create.assert_awaited_once_with(
        message_id=999,
        server_id=111,
        channel_id=555,
        actor_id=222,
        target_ids=[333, 444],
        reaction_emoji="👍",
        emoji_display="👍",
        curr_time=curr_time,
        reply_message_id=1001,
    )

    with (
        caplog.at_level(logging.ERROR),
        patch("services.fame.common.create_fame_message", new=AsyncMock(side_effect=RuntimeError("db error"))),
    ):
        fallback = await persist_fame_message_safely(
            ctx=ctx,
            message_id=999,
            channel_id=555,
            actor_id=222,
            target_ids=[333],
            reaction_emoji="👍",
            emoji_display="👍",
        )

    assert fallback is False
    assert "Failed to persist fame message 999" in caplog.text


async def test_get_user_fame_summary_loads_profile_and_embed_color():
    ctx = GuildContext(guild_id=111)
    pg_total = SimpleNamespace(total_fame=42)

    with (
        patch("services.fame.common.get_user_fame_total", new=AsyncMock(return_value=pg_total)) as mock_total,
        patch(
            "services.fame.common.get_embed_color",
            new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value),
        ) as mock_color,
    ):
        summary = await get_user_fame_summary(ctx=ctx, user=333)

    assert summary == FameProfileSummary(total_fame=42, embed_color=EmbedColor.BLURPLE.hex_value)
    mock_total.assert_awaited_once_with(server_id=111, user_id=333)
    mock_color.assert_awaited_once_with(guild_id=111)

    with (
        patch("services.fame.common.get_user_fame_total", new=AsyncMock(return_value=None)),
        patch("services.fame.common.get_embed_color", new=AsyncMock(return_value=EmbedColor.AQUA.hex_value)),
    ):
        missing_summary = await get_user_fame_summary(ctx=ctx, user=444)
    assert missing_summary == FameProfileSummary(total_fame=0, embed_color=EmbedColor.AQUA.hex_value)


async def test_load_server_fame_board_page_loads_from_data():
    curr_time = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    expected_page = UserFameTotalsPage(
        entries=(UserFameTotalEntry(user_id=333, total_fame=15, delta=3),),
        page=1,
        page_size=25,
        total_count=26,
        total_pages=2,
    )
    with patch("services.fame.common.get_user_fame_totals", new=AsyncMock(return_value=expected_page)) as mock_totals:
        board_page = await load_server_fame_board_page(
            server_id=111,
            page=1,
            page_size=25,
            curr_time=curr_time,
        )

    assert board_page == expected_page
    mock_totals.assert_awaited_once()
    assert mock_totals.await_args is not None
    assert mock_totals.await_args.kwargs["server_id"] == 111
    assert mock_totals.await_args.kwargs["curr_time"] == curr_time
    assert mock_totals.await_args.kwargs["page"] == 1
    assert mock_totals.await_args.kwargs["page_size"] == 25


async def test_load_server_fame_board_validates_and_resolves_profiles():
    curr_time = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    guild = MagicMock(spec=discord.Guild, id=111)
    bot = MagicMock(spec=discord.Client)
    ctx = GuildContext(guild_id=111, guild=guild, bot=bot, curr_time=curr_time)

    with pytest.raises(ValueError, match="page_size must be positive"):
        await load_server_fame_board(ctx=ctx, page_size=0)

    expected_page = UserFameTotalsPage(
        entries=(UserFameTotalEntry(user_id=333, total_fame=15, delta=3),),
        page=0,
        page_size=10,
        total_count=1,
        total_pages=1,
    )
    resolved_profiles = {"333": ResolvedUserProfile(display_name="Bob", avatar_urls=("https://cdn.example/bob.png",))}

    with (
        patch(
            "services.fame.common.load_server_fame_board_page",
            new=AsyncMock(return_value=expected_page),
        ) as mock_page,
        patch(
            "services.fame.common.get_embed_color",
            new=AsyncMock(return_value=EmbedColor.AQUA.hex_value),
        ) as mock_clr,
        patch(
            "services.fame.common.resolve_user_profiles",
            new=AsyncMock(return_value=resolved_profiles),
        ) as mock_prof,
    ):
        loaded = await load_server_fame_board(ctx=ctx, page=0, page_size=10)

    assert loaded == FameBoardLoadResult(
        page=expected_page,
        profiles=resolved_profiles,
        embed_color=EmbedColor.AQUA.hex_value,
    )
    mock_page.assert_awaited_once_with(server_id=111, page=0, page_size=10, curr_time=curr_time)
    mock_clr.assert_awaited_once_with(guild_id=111)
    mock_prof.assert_awaited_once_with(guild=guild, bot=bot, user_ids=[333])


def test_fame_action_spec_presets():
    assert SLASH_RAISE_FAME.action == "raise"
    assert SLASH_RAISE_FAME.action_past == "raised"
    assert SLASH_RAISE_FAME.delta == 1
    assert SLASH_RAISE_FAME.source == FameSource.FAME_RAISE_COMMAND
    assert SLASH_RAISE_FAME.include_join_in_reaction is False

    assert SLASH_DROP_FAME.action == "drop"
    assert SLASH_DROP_FAME.action_past == "dropped"
    assert SLASH_DROP_FAME.delta == -1
    assert SLASH_DROP_FAME.source == FameSource.FAME_DROP_COMMAND
    assert SLASH_DROP_FAME.include_join_in_reaction is False

    assert MENTION_RAISE_FAME.action == "raise"
    assert MENTION_RAISE_FAME.source == FameSource.FAME_MENTION_COMMAND
    assert MENTION_RAISE_FAME.include_join_in_reaction is True

    assert MENTION_DROP_FAME.action == "drop"
    assert MENTION_DROP_FAME.source == FameSource.DEFAME_MENTION_COMMAND
    assert MENTION_DROP_FAME.include_join_in_reaction is False


def test_fame_error_guild_only_context():
    err = FameError.guild_only()
    assert err.code is CommonErrorCode.GUILD_ONLY
    assert err.context == FameErrorContext()
