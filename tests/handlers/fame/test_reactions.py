import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

from command_docs.fame import FAME_COMMAND_DOCS
from domain.fame.constants import REACTION_FAME_MAX_AGE
from domain.fame.models import MENTION_RAISE_FAME, FameJoinReactionCheck, FameReplyReactionUpdate
from handlers.fame.mention import handle_mention_fame
from handlers.fame.reactions import (
    FameMessageEditDebouncer,
    FameReplyEditOutcome,
    edit_fame_reply_message,
    handle_fame_reaction,
)
from services.fame.common import ResolvedFameReactionEmoji
from services.fame.mentions import MentionFameResult
from services.fame.parser import FameMentionParseResult
from tests.factories import make_server_config
from utils.idempotency import IdempotencyGuard, build_message_idempotency_key
from utils.lock import KeyedAsyncLock

_UNSET = object()


def _make_bot(*, bot_id: int | None = 999, guild: MagicMock | None = None) -> MagicMock:
    bot = MagicMock(spec=discord.Client)
    if bot_id is None:
        bot.user = None
    else:
        bot.user = MagicMock(spec=discord.ClientUser)
        bot.user.id = bot_id
    bot.get_guild = MagicMock(return_value=guild)
    bot.get_channel = MagicMock(return_value=None)
    bot.get_partial_messageable = MagicMock()
    return bot


def _make_payload(
    *,
    guild_id: int | None = 111,
    channel_id: int = 444,
    message_id: int | None = None,
    user_id: int = 222,
    message_author_id: int | None = 333,
    emoji: object = _UNSET,
    member_bot: bool | None = False,
    member_system: bool = False,
) -> MagicMock:
    payload = MagicMock(spec=discord.RawReactionActionEvent)
    payload.guild_id = guild_id
    payload.channel_id = channel_id
    payload.message_id = message_id if message_id is not None else discord.utils.time_snowflake(datetime.now(UTC))
    payload.user_id = user_id
    payload.message_author_id = message_author_id
    if emoji is _UNSET:
        partial_emoji = MagicMock(spec=discord.PartialEmoji)
        partial_emoji.id = 777
        partial_emoji.name = "plusfame"
        payload.emoji = partial_emoji
    else:
        payload.emoji = emoji

    if member_bot is None:
        payload.member = None
    else:
        member = MagicMock(spec=discord.Member)
        member.id = user_id
        member.bot = member_bot
        member.system = member_system
        payload.member = member
    return payload


@pytest.mark.parametrize(
    "payload_kwargs",
    [
        {"guild_id": None},
        {"emoji": None},
        {"emoji": discord.PartialEmoji(name="   ")},
        {"user_id": 999},
        {"message_author_id": 999},
        {"member_bot": True},
        {"member_system": True},
        {"user_id": 222, "message_author_id": 222},
    ],
)
async def test_handle_fame_reaction_early_guards_skip_config_and_service_calls(payload_kwargs: dict[str, object]):
    bot = _make_bot(bot_id=999)
    payload = _make_payload(**payload_kwargs)  # type: ignore[arg-type]

    with (
        patch("handlers.fame.reactions.load_reaction_server_config", new=AsyncMock()) as mock_cfg,
        patch("handlers.fame.reactions.resolve_fame_join_reaction", new=AsyncMock()) as mock_resolve_reply,
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock()) as mock_delta,
        patch("handlers.fame.reactions.is_bot_or_unresolvable", new=AsyncMock()) as mock_bot_check,
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock()) as mock_author,
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record,
    ):
        await handle_fame_reaction(bot=bot, payload=payload)

    mock_cfg.assert_not_awaited()
    mock_resolve_reply.assert_not_awaited()
    mock_delta.assert_not_awaited()
    mock_bot_check.assert_not_awaited()
    mock_author.assert_not_awaited()
    mock_record.assert_not_awaited()


async def test_handle_fame_reaction_exits_early_when_config_missing_or_unrelated_emoji():
    bot = _make_bot(bot_id=999)
    payload = _make_payload(emoji=discord.PartialEmoji(name="😂"))

    with (
        patch("handlers.fame.reactions.load_reaction_server_config", new=AsyncMock(return_value=None)),
        patch("handlers.fame.reactions.resolve_fame_join_reaction", new=AsyncMock()) as mock_resolve_reply,
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock()) as mock_delta,
    ):
        await handle_fame_reaction(bot=bot, payload=payload)
    mock_resolve_reply.assert_not_awaited()
    mock_delta.assert_not_awaited()

    # Unrelated emoji (including an old emoji after config change) exits without DB lookups
    cfg = make_server_config(server_id=111, fame_emoji_id="⭐", defame_emoji_id="👎")
    with (
        patch("handlers.fame.reactions.load_reaction_server_config", new=AsyncMock(return_value=cfg)),
        patch("handlers.fame.reactions.resolve_fame_join_reaction", new=AsyncMock()) as mock_resolve_reply,
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock()) as mock_delta,
    ):
        await handle_fame_reaction(bot=bot, payload=payload)
    mock_resolve_reply.assert_not_awaited()
    mock_delta.assert_not_awaited()


async def test_handle_fame_reaction_accepts_message_at_exact_24h_boundary():
    guild = MagicMock(spec=discord.Guild)
    bot = _make_bot(guild=guild)
    cfg = make_server_config(server_id=111, fame_emoji_id="777")
    msg_id = discord.utils.time_snowflake(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    exact_boundary_now = discord.utils.snowflake_time(msg_id) + REACTION_FAME_MAX_AGE
    payload = _make_payload(message_id=msg_id)

    mock_datetime = MagicMock(wraps=datetime)
    mock_datetime.now.return_value = exact_boundary_now

    with (
        patch("handlers.fame.reactions.datetime", mock_datetime),
        patch("handlers.fame.reactions.load_reaction_server_config", new=AsyncMock(return_value=cfg)),
        patch(
            "handlers.fame.reactions.resolve_fame_join_reaction",
            new=AsyncMock(return_value=FameJoinReactionCheck(status="not_found")),
        ),
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock(return_value=1)),
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock(return_value=333)),
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record,
    ):
        await handle_fame_reaction(bot=bot, payload=payload)

    mock_record.assert_awaited_once_with(
        server_id=111,
        giver_id=222,
        receiver_id=333,
        message_id=msg_id,
        delta=1,
    )


async def test_handle_fame_reaction_skips_general_fame_when_old_or_delta_is_none():
    bot = _make_bot()
    cfg = make_server_config(server_id=111, fame_emoji_id="777")

    old_msg_id = discord.utils.time_snowflake(datetime.now(UTC) - REACTION_FAME_MAX_AGE - timedelta(minutes=1))
    old_payload = _make_payload(message_id=old_msg_id)
    with (
        patch("handlers.fame.reactions.load_reaction_server_config", new=AsyncMock(return_value=cfg)),
        patch(
            "handlers.fame.reactions.resolve_fame_join_reaction",
            new=AsyncMock(return_value=FameJoinReactionCheck(status="not_found")),
        ),
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock()) as mock_delta,
    ):
        await handle_fame_reaction(bot=bot, payload=old_payload)
    mock_delta.assert_not_awaited()

    fresh_payload = _make_payload()
    with (
        patch("handlers.fame.reactions.load_reaction_server_config", new=AsyncMock(return_value=cfg)),
        patch(
            "handlers.fame.reactions.resolve_fame_join_reaction",
            new=AsyncMock(return_value=FameJoinReactionCheck(status="not_found")),
        ),
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock(return_value=None)) as mock_delta,
        patch("handlers.fame.reactions.is_bot_or_unresolvable", new=AsyncMock()) as mock_bot_check,
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock()) as mock_author,
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record,
    ):
        await handle_fame_reaction(bot=bot, payload=fresh_payload)

    mock_delta.assert_awaited_once_with(
        server_id=111,
        user_id=222,
        reaction_emoji="777",
        reactor=fresh_payload.member,
        guild=None,
        config=cfg,
    )
    mock_bot_check.assert_not_awaited()
    mock_author.assert_not_awaited()
    mock_record.assert_not_awaited()


async def test_handle_fame_reaction_unset_fame_emoji_checks_tracked_then_exits_without_general_fame():
    bot = _make_bot(bot_id=999)
    cfg = make_server_config(server_id=111, fame_emoji_id=None, defame_emoji_id=None)
    payload = _make_payload(emoji=discord.PartialEmoji(name="👍"))

    with (
        patch("handlers.fame.reactions.load_reaction_server_config", new=AsyncMock(return_value=cfg)),
        patch(
            "handlers.fame.reactions.resolve_fame_join_reaction",
            new=AsyncMock(return_value=FameJoinReactionCheck(status="not_found")),
        ) as mock_resolve_reply,
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock()) as mock_delta,
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record,
    ):
        await handle_fame_reaction(bot=bot, payload=payload)

    mock_resolve_reply.assert_awaited_once()
    mock_delta.assert_not_awaited()
    mock_record.assert_not_awaited()


async def test_handle_fame_reaction_checks_uncached_reactor_only_when_member_missing():
    guild = MagicMock(spec=discord.Guild)
    bot = _make_bot(guild=guild)
    cfg = make_server_config(server_id=111, fame_emoji_id="777")
    payload = _make_payload(member_bot=None)

    with (
        patch("handlers.fame.reactions.load_reaction_server_config", new=AsyncMock(return_value=cfg)),
        patch(
            "handlers.fame.reactions.resolve_fame_join_reaction",
            new=AsyncMock(return_value=FameJoinReactionCheck(status="not_found")),
        ),
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock(return_value=1)),
        patch("handlers.fame.reactions.is_bot_or_unresolvable", new=AsyncMock(return_value=True)) as mock_bot_check,
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock()) as mock_author,
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record,
    ):
        await handle_fame_reaction(bot=bot, payload=payload)

    mock_bot_check.assert_awaited_once_with(bot=bot, guild=guild, user_id=222)
    mock_author.assert_not_awaited()
    mock_record.assert_not_awaited()

    with (
        patch("handlers.fame.reactions.load_reaction_server_config", new=AsyncMock(return_value=cfg)),
        patch(
            "handlers.fame.reactions.resolve_fame_join_reaction",
            new=AsyncMock(return_value=FameJoinReactionCheck(status="not_found")),
        ),
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock(return_value=1)),
        patch("handlers.fame.reactions.is_bot_or_unresolvable", new=AsyncMock(return_value=False)) as mock_bot_check,
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock(return_value=333)),
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record,
    ):
        await handle_fame_reaction(bot=bot, payload=payload)

    mock_bot_check.assert_awaited_once_with(bot=bot, guild=guild, user_id=222)
    mock_record.assert_awaited_once()


@pytest.mark.parametrize("resolved_author_id", [None, 222])
async def test_handle_fame_reaction_skips_when_author_missing_or_self(resolved_author_id: int | None):
    guild = MagicMock(spec=discord.Guild)
    bot = _make_bot(guild=guild)
    cfg = make_server_config(server_id=111, fame_emoji_id="777")
    payload = _make_payload(user_id=222, message_author_id=None)

    with (
        patch("handlers.fame.reactions.load_reaction_server_config", new=AsyncMock(return_value=cfg)),
        patch(
            "handlers.fame.reactions.resolve_fame_join_reaction",
            new=AsyncMock(return_value=FameJoinReactionCheck(status="not_found")),
        ),
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock(return_value=1)),
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock(return_value=resolved_author_id)),
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record,
    ):
        await handle_fame_reaction(bot=bot, payload=payload)

    mock_record.assert_not_awaited()


@pytest.mark.parametrize(
    ("bot_id", "emoji", "expected_emoji_str", "delta", "fame_emoji_id", "defame_emoji_id"),
    [
        (999, discord.PartialEmoji(name="plusfame", id=777), "777", 1, "777", None),
        (None, discord.PartialEmoji(name="👎"), "👎", -1, None, "👎"),
    ],
)
async def test_handle_fame_reaction_records_fame_with_and_without_bot_user(
    bot_id: int | None,
    emoji: discord.PartialEmoji,
    expected_emoji_str: str,
    delta: int,
    fame_emoji_id: str | None,
    defame_emoji_id: str | None,
):
    guild = MagicMock(spec=discord.Guild)
    bot = _make_bot(bot_id=bot_id, guild=guild)
    cfg = make_server_config(server_id=111, fame_emoji_id=fame_emoji_id, defame_emoji_id=defame_emoji_id)
    payload = _make_payload(emoji=emoji)

    with (
        patch("handlers.fame.reactions.load_reaction_server_config", new=AsyncMock(return_value=cfg)),
        patch(
            "handlers.fame.reactions.resolve_fame_join_reaction",
            new=AsyncMock(return_value=FameJoinReactionCheck(status="not_found")),
        ),
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock(return_value=delta)) as mock_delta,
        patch("handlers.fame.reactions.is_bot_or_unresolvable", new=AsyncMock()) as mock_bot_check,
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock(return_value=333)) as mock_author,
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record,
    ):
        await handle_fame_reaction(bot=bot, payload=payload)

    mock_delta.assert_awaited_once_with(
        server_id=111,
        user_id=222,
        reaction_emoji=expected_emoji_str,
        reactor=payload.member,
        guild=guild,
        config=cfg,
    )
    mock_bot_check.assert_not_awaited()
    mock_author.assert_awaited_once_with(bot=bot, payload=payload, guild=guild)
    mock_record.assert_awaited_once_with(
        server_id=111,
        giver_id=222,
        receiver_id=333,
        message_id=payload.message_id,
        delta=delta,
    )


async def test_handle_fame_reaction_defame_emoji_on_tracked_fame_message_falls_through_to_defame_author():
    guild = MagicMock(spec=discord.Guild)
    bot = _make_bot(bot_id=999, guild=guild)
    cfg = make_server_config(server_id=111, fame_emoji_id="👍", defame_emoji_id="👎")
    payload = _make_payload(
        user_id=444,
        message_author_id=222,
        emoji=discord.PartialEmoji(name="👎"),
    )

    with (
        patch("handlers.fame.reactions.load_reaction_server_config", new=AsyncMock(return_value=cfg)),
        patch("handlers.fame.reactions.resolve_fame_join_reaction", new=AsyncMock()) as mock_resolve_reply,
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock(return_value=-1)),
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock(return_value=222)),
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record,
    ):
        await handle_fame_reaction(bot=bot, payload=payload)

    mock_resolve_reply.assert_not_awaited()
    mock_record.assert_awaited_once_with(
        server_id=111,
        giver_id=444,
        receiver_id=222,
        message_id=payload.message_id,
        delta=-1,
    )


async def test_handle_fame_reaction_routes_tracked_author_message_regardless_of_age_and_debounces():
    guild = MagicMock(spec=discord.Guild)
    bot = _make_bot(bot_id=999, guild=guild)
    cfg = make_server_config(server_id=111, fame_emoji_id="👍")
    old_msg_id = discord.utils.time_snowflake(datetime.now(UTC) - timedelta(days=30))
    payload = _make_payload(
        message_id=old_msg_id,
        user_id=444,
        message_author_id=222,
        emoji=discord.PartialEmoji(name="👍"),
        member_bot=None,
    )
    update = FameReplyReactionUpdate(
        server_id=111,
        channel_id=444,
        reply_message_id=1001,
        actor_id=222,
        display_target_ids=(333,),
        emoji_display="👍",
        join_count=1,
    )
    debouncer = MagicMock(spec=FameMessageEditDebouncer)

    with (
        patch("handlers.fame.reactions.load_reaction_server_config", new=AsyncMock(return_value=cfg)),
        patch(
            "handlers.fame.reactions.resolve_fame_join_reaction",
            new=AsyncMock(return_value=FameJoinReactionCheck(status="ready")),
        ),
        patch("handlers.fame.reactions.is_bot_or_unresolvable", new=AsyncMock(return_value=False)),
        patch(
            "handlers.fame.reactions.record_fame_join_reaction",
            new=AsyncMock(return_value=update),
        ) as mock_record_reply,
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock()) as mock_general_delta,
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record_general,
    ):
        await handle_fame_reaction(bot=bot, payload=payload, debouncer=debouncer)

    mock_record_reply.assert_awaited_once_with(guild_id=111, message_id=old_msg_id, giver_id=444)
    debouncer.schedule.assert_called_once_with(bot=bot, update=update)
    mock_general_delta.assert_not_awaited()
    mock_record_general.assert_not_awaited()

    # Ineligible (e.g. sole target or changed emoji) and error (fail-closed) stop without crediting author
    for blocking_status in ("ineligible", "error"):
        with (
            patch("handlers.fame.reactions.load_reaction_server_config", new=AsyncMock(return_value=cfg)),
            patch(
                "handlers.fame.reactions.resolve_fame_join_reaction",
                new=AsyncMock(return_value=FameJoinReactionCheck(status=blocking_status)),
            ),
            patch("handlers.fame.reactions.record_fame_join_reaction", new=AsyncMock()) as mock_record_reply,
            patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock()) as mock_general_delta,
            patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record_general,
        ):
            await handle_fame_reaction(bot=bot, payload=payload, debouncer=debouncer)
        mock_record_reply.assert_not_awaited()
        mock_general_delta.assert_not_awaited()
        mock_record_general.assert_not_awaited()


@pytest.mark.parametrize("guild_emoji_available", [None, False])
async def test_handle_fame_reaction_unavailable_custom_fame_emoji_still_checks_tracked_fame_messages(
    guild_emoji_available: bool | None,
):
    guild = MagicMock(spec=discord.Guild)
    if guild_emoji_available is None:
        guild.get_emoji = MagicMock(return_value=None)
    else:
        unavailable_emoji = MagicMock(spec=discord.Emoji)
        unavailable_emoji.available = False
        guild.get_emoji = MagicMock(return_value=unavailable_emoji)
    bot = _make_bot(bot_id=999, guild=guild)
    cfg = make_server_config(server_id=111, fame_emoji_id="777")
    payload = _make_payload(
        user_id=444,
        message_author_id=222,
        emoji=discord.PartialEmoji(name="plusfame", id=777),
    )

    # Ineligible on tracked fame_message must block general reaction fame (no author credit)
    with (
        patch("handlers.fame.reactions.load_reaction_server_config", new=AsyncMock(return_value=cfg)),
        patch(
            "handlers.fame.reactions.resolve_fame_join_reaction",
            new=AsyncMock(return_value=FameJoinReactionCheck(status="ineligible")),
        ) as mock_resolve,
        patch("handlers.fame.reactions.record_fame_join_reaction", new=AsyncMock()) as mock_record_join,
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record_general,
    ):
        await handle_fame_reaction(bot=bot, payload=payload)
    mock_resolve.assert_awaited_once()
    mock_record_join.assert_not_awaited()
    mock_record_general.assert_not_awaited()

    # Ready on tracked fame_message records join-in without crediting author
    update = FameReplyReactionUpdate(
        server_id=111,
        channel_id=444,
        reply_message_id=1001,
        actor_id=222,
        display_target_ids=(333,),
        emoji_display="<:plusfame:777>",
        join_count=1,
    )
    debouncer = MagicMock(spec=FameMessageEditDebouncer)
    with (
        patch("handlers.fame.reactions.load_reaction_server_config", new=AsyncMock(return_value=cfg)),
        patch(
            "handlers.fame.reactions.resolve_fame_join_reaction",
            new=AsyncMock(return_value=FameJoinReactionCheck(status="ready")),
        ) as mock_resolve,
        patch(
            "handlers.fame.reactions.record_fame_join_reaction",
            new=AsyncMock(return_value=update),
        ) as mock_record_join,
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record_general,
    ):
        await handle_fame_reaction(bot=bot, payload=payload, debouncer=debouncer)
    mock_resolve.assert_awaited_once()
    mock_record_join.assert_awaited_once_with(guild_id=111, message_id=payload.message_id, giver_id=444)
    debouncer.schedule.assert_called_once_with(bot=bot, update=update)
    mock_record_general.assert_not_awaited()

    # Not found in fame_messages falls through to normal 24h general reaction fame
    with (
        patch("handlers.fame.reactions.load_reaction_server_config", new=AsyncMock(return_value=cfg)),
        patch(
            "handlers.fame.reactions.resolve_fame_join_reaction",
            new=AsyncMock(return_value=FameJoinReactionCheck(status="not_found")),
        ) as mock_resolve,
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock(return_value=1)),
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock(return_value=222)),
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record_general,
    ):
        await handle_fame_reaction(bot=bot, payload=payload)
    mock_resolve.assert_awaited_once()
    mock_record_general.assert_awaited_once_with(
        server_id=111,
        giver_id=444,
        receiver_id=222,
        message_id=payload.message_id,
        delta=1,
    )


async def test_edit_fame_reply_message_uses_partial_message_and_handles_http_errors():
    partial_msg = MagicMock()
    partial_msg.edit = AsyncMock()
    channel = MagicMock()
    channel.get_partial_message = MagicMock(return_value=partial_msg)
    bot = _make_bot()
    bot.get_channel.return_value = None
    bot.get_partial_messageable.return_value = channel

    update = FameReplyReactionUpdate(
        server_id=111,
        channel_id=444,
        reply_message_id=888,
        actor_id=222,
        display_target_ids=(333,),
        emoji_display="👍",
        join_count=3,
    )
    assert await edit_fame_reply_message(bot=bot, update=update) is FameReplyEditOutcome.APPLIED
    bot.get_partial_messageable.assert_called_once_with(444, guild_id=111)
    channel.get_partial_message.assert_called_once_with(888)
    partial_msg.edit.assert_awaited_once()
    edit_kwargs = partial_msg.edit.await_args.kwargs
    assert edit_kwargs["content"] == (
        "<@222> and 3 other members have raised <@333>'s level of fame. "
        "React to <@222>'s message with 👍 to also raise their level of fame."
    )
    assert isinstance(edit_kwargs["allowed_mentions"], discord.AllowedMentions)
    assert edit_kwargs["allowed_mentions"].users is False

    partial_msg.edit.side_effect = discord.NotFound(MagicMock(status=404, reason="Not Found"), "Unknown Message")
    assert await edit_fame_reply_message(bot=bot, update=update) is FameReplyEditOutcome.TERMINAL_ERROR

    partial_msg.edit.side_effect = discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Missing Access")
    assert await edit_fame_reply_message(bot=bot, update=update) is FameReplyEditOutcome.TERMINAL_ERROR

    partial_msg.edit.side_effect = discord.HTTPException(MagicMock(status=500, reason="Error"), "Server error")
    assert await edit_fame_reply_message(bot=bot, update=update) is FameReplyEditOutcome.RETRYABLE_ERROR

    partial_msg.edit.side_effect = TimeoutError("timed out")
    assert await edit_fame_reply_message(bot=bot, update=update) is FameReplyEditOutcome.RETRYABLE_ERROR


async def test_fame_message_edit_debouncer_coalesces_monotonic_and_cancels_cleanly():
    bot = _make_bot()
    debouncer = FameMessageEditDebouncer(delay_seconds=0.02, max_tracked_counts=2)
    applied_counts: list[int] = []
    edit_gate = asyncio.Event()

    def _make_update(reply_msg_id: int, count: int) -> FameReplyReactionUpdate:
        return FameReplyReactionUpdate(
            server_id=111,
            channel_id=444,
            reply_message_id=reply_msg_id,
            actor_id=222,
            display_target_ids=(333,),
            emoji_display="👍",
            join_count=count,
        )

    async def fake_edit(*, bot: discord.Client, update: FameReplyReactionUpdate) -> FameReplyEditOutcome:
        del bot
        applied_counts.append(update.join_count)
        if update.join_count == 3:
            await edit_gate.wait()
        return FameReplyEditOutcome.APPLIED

    with patch("handlers.fame.reactions.edit_fame_reply_message", side_effect=fake_edit):
        # Rapid burst coalesces to max count (3), ignoring lower out-of-order count (2)
        debouncer.schedule(bot=bot, update=_make_update(888, 1))
        debouncer.schedule(bot=bot, update=_make_update(888, 3))
        debouncer.schedule(bot=bot, update=_make_update(888, 2))
        await asyncio.sleep(0.04)
        assert applied_counts == [3]

        # New higher count arriving while 3 is in-flight runs in the next loop iteration
        debouncer.schedule(bot=bot, update=_make_update(888, 4))
        edit_gate.set()
        await asyncio.sleep(0.04)
        assert applied_counts == [3, 4]

        # Stale count <= last applied (4) is ignored
        debouncer.schedule(bot=bot, update=_make_update(888, 4))
        await asyncio.sleep(0.03)
        assert applied_counts == [3, 4]

        # Eviction keeps _last_applied_counts bounded by max_tracked_counts=2
        debouncer.schedule(bot=bot, update=_make_update(889, 1))
        debouncer.schedule(bot=bot, update=_make_update(890, 1))
        await asyncio.sleep(0.04)
        assert len(debouncer._last_applied_counts) == 2

    # aclose cancels pending tasks without waiting for long sleep
    long_debouncer = FameMessageEditDebouncer(delay_seconds=60.0)
    long_debouncer.schedule(bot=bot, update=_make_update(999, 1))
    assert 999 in long_debouncer._tasks
    await long_debouncer.aclose()
    assert long_debouncer._tasks == {}
    assert long_debouncer._pending == {}


async def test_fame_message_edit_debouncer_retries_transient_errors_once_and_stops_on_terminal():
    bot = _make_bot()

    def _make_update(reply_msg_id: int, count: int) -> FameReplyReactionUpdate:
        return FameReplyReactionUpdate(
            server_id=111,
            channel_id=444,
            reply_message_id=reply_msg_id,
            actor_id=222,
            display_target_ids=(333,),
            emoji_display="👍",
            join_count=count,
        )

    # Single retryable failure retries once and succeeds, recording join_count only after APPLIED
    retry_debouncer = FameMessageEditDebouncer(delay_seconds=0.01)
    retry_outcomes = [FameReplyEditOutcome.RETRYABLE_ERROR, FameReplyEditOutcome.APPLIED]
    retry_calls: list[int] = []

    async def fake_retry_then_ok(*, bot: discord.Client, update: FameReplyReactionUpdate) -> FameReplyEditOutcome:
        del bot
        retry_calls.append(update.join_count)
        return retry_outcomes.pop(0)

    with patch("handlers.fame.reactions.edit_fame_reply_message", side_effect=fake_retry_then_ok):
        retry_debouncer.schedule(bot=bot, update=_make_update(700, 1))
        await asyncio.sleep(0.05)

    assert retry_calls == [1, 1]
    assert retry_debouncer._last_applied_counts.get(700) == 1

    # Repeated retryable failures stop after 1 retry without poisoning _last_applied_counts
    fail_debouncer = FameMessageEditDebouncer(delay_seconds=0.01)
    fail_calls: list[int] = []

    async def fake_always_retryable(*, bot: discord.Client, update: FameReplyReactionUpdate) -> FameReplyEditOutcome:
        del bot
        fail_calls.append(update.join_count)
        return FameReplyEditOutcome.RETRYABLE_ERROR

    with patch("handlers.fame.reactions.edit_fame_reply_message", side_effect=fake_always_retryable):
        fail_debouncer.schedule(bot=bot, update=_make_update(701, 2))
        await asyncio.sleep(0.06)

    assert fail_calls == [2, 2]
    assert 701 not in fail_debouncer._last_applied_counts
    assert fail_debouncer._pending == {}

    # Terminal error stops immediately without retrying and leaves _pending clean
    term_debouncer = FameMessageEditDebouncer(delay_seconds=0.01)
    term_calls: list[int] = []

    async def fake_terminal(*, bot: discord.Client, update: FameReplyReactionUpdate) -> FameReplyEditOutcome:
        del bot
        term_calls.append(update.join_count)
        return FameReplyEditOutcome.TERMINAL_ERROR

    with patch("handlers.fame.reactions.edit_fame_reply_message", side_effect=fake_terminal):
        term_debouncer.schedule(bot=bot, update=_make_update(702, 1))
        await asyncio.sleep(0.04)

    assert term_calls == [1]
    assert 702 not in term_debouncer._last_applied_counts
    assert term_debouncer._pending == {}


async def test_handle_fame_reaction_waits_for_in_flight_mention_persistence_lock():
    guild = MagicMock(spec=discord.Guild)
    bot = _make_bot(bot_id=999, guild=guild)
    cfg = make_server_config(server_id=111, fame_emoji_id="👍")
    shared_locks: KeyedAsyncLock[int] = KeyedAsyncLock()
    mention_locks: KeyedAsyncLock[tuple[int, int]] = KeyedAsyncLock()
    events: list[str] = []
    persist_started = asyncio.Event()
    release_persist = asyncio.Event()

    bob = MagicMock(spec=discord.Member)
    bob.id = 333
    bob.bot = False
    bob.system = False
    author_msg = MagicMock(spec=discord.Message, id=123456, channel=MagicMock(id=444))
    author_msg.add_reaction = AsyncMock()
    reply_msg = MagicMock(spec=discord.Message, id=789012, channel=MagicMock(id=444))

    context = MagicMock(spec=commands.Context)
    context.author = MagicMock(spec=discord.Member, id=222)
    context.guild = guild
    context.guild.id = 111
    context.channel = MagicMock(id=444)
    context.message = author_msg
    context.reply = AsyncMock(return_value=reply_msg)

    join_emoji = ResolvedFameReactionEmoji(reaction_emoji="👍", emoji_display="👍", react_arg="👍")
    outcome = MentionFameResult(
        status="success",
        parsed=FameMentionParseResult(targets=(bob,), all_targets=(bob,), include_actor=False),
        join_emoji=join_emoji,
    )

    async def slow_persist(**kwargs):
        assert kwargs["message_id"] == 123456
        assert kwargs["reply_message_id"] == 789012
        events.append("persist_start")
        persist_started.set()
        await release_persist.wait()
        events.append("persist_done")
        return True

    async def fake_resolve(**kwargs):
        del kwargs
        events.append("resolve_reaction")
        return FameJoinReactionCheck(status="ready")

    payload = _make_payload(
        channel_id=444,
        message_id=123456,
        user_id=444,
        message_author_id=222,
        emoji=discord.PartialEmoji(name="👍"),
        member_bot=False,
    )
    update = FameReplyReactionUpdate(
        server_id=111,
        channel_id=444,
        reply_message_id=789012,
        actor_id=222,
        display_target_ids=(333,),
        emoji_display="👍",
        join_count=1,
    )

    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=True)),
        patch("handlers.fame.mention.execute_mention_fame", new=AsyncMock(return_value=outcome)),
        patch("handlers.fame.mention.persist_fame_message_safely", side_effect=slow_persist),
        patch("handlers.fame.reactions.load_reaction_server_config", new=AsyncMock(return_value=cfg)),
        patch("handlers.fame.reactions.resolve_fame_join_reaction", side_effect=fake_resolve),
        patch("handlers.fame.reactions.record_fame_join_reaction", new=AsyncMock(return_value=update)) as mock_record,
        patch("handlers.fame.reactions.edit_fame_reply_message", new=AsyncMock()) as mock_edit,
    ):
        mention_task = asyncio.create_task(
            handle_mention_fame(
                bot=MagicMock(spec=commands.Bot),
                mention_locks=mention_locks,
                context=context,
                args="<@333>",
                spec=MENTION_RAISE_FAME,
                doc=FAME_COMMAND_DOCS,
                command_path="fame",
                message_locks=shared_locks,
            )
        )
        await persist_started.wait()
        reaction_task = asyncio.create_task(
            handle_fame_reaction(
                bot=bot,
                payload=payload,
                message_locks=shared_locks,
            )
        )
        await asyncio.sleep(0)
        assert events == ["persist_start"]
        release_persist.set()
        await asyncio.gather(mention_task, reaction_task)

    assert events == ["persist_start", "persist_done", "resolve_reaction"]
    mock_record.assert_awaited_once_with(guild_id=111, message_id=123456, giver_id=444)
    mock_edit.assert_awaited_once_with(bot=bot, update=update)
    author_msg.add_reaction.assert_awaited_once_with("👍")
    assert len(shared_locks) == 0


async def test_handle_fame_reaction_waits_for_inflight_bot_mention_idempotency_lock_before_general_fame():
    guild = MagicMock(spec=discord.Guild)
    bot = _make_bot(bot_id=999, guild=guild)
    bot.mention_idempotency = IdempotencyGuard()
    cfg = make_server_config(server_id=111, fame_emoji_id="⭐")
    unlocked_message_locks: KeyedAsyncLock[int] = KeyedAsyncLock()

    payload = _make_payload(
        channel_id=444,
        message_id=123456,
        user_id=444,
        message_author_id=222,
        emoji=discord.PartialEmoji(name="⭐"),
        member_bot=False,
    )
    update = FameReplyReactionUpdate(
        server_id=111,
        channel_id=444,
        reply_message_id=789012,
        actor_id=222,
        display_target_ids=(333,),
        emoji_display="⭐",
        join_count=1,
    )

    idempotency_key = build_message_idempotency_key(guild_id=111, message_id=123456)
    with (
        patch("handlers.fame.reactions.load_reaction_server_config", new=AsyncMock(return_value=cfg)),
        patch(
            "handlers.fame.reactions.resolve_fame_join_reaction",
            new=AsyncMock(return_value=FameJoinReactionCheck(status="ready")),
        ) as mock_resolve,
        patch(
            "handlers.fame.reactions.record_fame_join_reaction",
            new=AsyncMock(return_value=update),
        ) as mock_record_join,
        patch("handlers.fame.reactions.edit_fame_reply_message", new=AsyncMock()) as mock_edit,
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record_general,
    ):
        async with bot.mention_idempotency.acquire(idempotency_key):
            reaction_task = asyncio.create_task(
                handle_fame_reaction(
                    bot=bot,
                    payload=payload,
                    message_locks=unlocked_message_locks,
                )
            )
            await asyncio.sleep(0)
            mock_resolve.assert_not_awaited()
        await reaction_task

    mock_resolve.assert_awaited_once()
    mock_record_join.assert_awaited_once_with(guild_id=111, message_id=123456, giver_id=444)
    mock_edit.assert_awaited_once_with(bot=bot, update=update)
    mock_record_general.assert_not_awaited()
    assert len(bot.mention_idempotency.locks) == 0


async def test_reaction_fast_path_and_debouncer_record_metrics():
    from data.metrics.constants import MetricUserType
    from data.metrics.types import FlushUsageMetricsResult
    from utils.metrics import MetricsCollector, set_metrics_collector

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    bot = _make_bot(bot_id=999, guild=MagicMock(spec=discord.Guild))
    cfg = make_server_config(server_id=111, fame_emoji_id="⭐")
    unrelated_payload = _make_payload(
        channel_id=444,
        message_id=123456,
        user_id=444,
        message_author_id=222,
        emoji=discord.PartialEmoji(name="🎉"),
        member_bot=False,
    )
    with patch("handlers.fame.reactions.load_reaction_server_config", new=AsyncMock(return_value=cfg)):
        await handle_fame_reaction(bot=bot, payload=unrelated_payload)

    debouncer = FameMessageEditDebouncer(delay_seconds=0.01)
    u1 = FameReplyReactionUpdate(
        server_id=111,
        channel_id=444,
        reply_message_id=789,
        actor_id=222,
        display_target_ids=(333,),
        emoji_display="👍",
        join_count=1,
    )
    u2 = FameReplyReactionUpdate(
        server_id=111,
        channel_id=444,
        reply_message_id=789,
        actor_id=222,
        display_target_ids=(333,),
        emoji_display="👍",
        join_count=2,
    )
    with patch(
        "handlers.fame.reactions.edit_fame_reply_message",
        new=AsyncMock(return_value=FameReplyEditOutcome.APPLIED),
    ):
        debouncer.schedule(bot=bot, update=u1)
        debouncer.schedule(bot=bot, update=u2)
        await asyncio.sleep(0.05)
    await debouncer.aclose()

    await collector.flush_once()
    assert flush_mock.await_args is not None
    counters, _, _ = flush_mock.await_args.args
    counter_map = {c.metric_key: (c.delta, c.user_type) for c in counters}
    assert counter_map["reaction.fast_path.dropped"] == (1, MetricUserType.SYSTEM)
    assert counter_map["debouncer.fame_edit.scheduled"] == (2, MetricUserType.SYSTEM)
    assert counter_map["debouncer.fame_edit.coalesced"] == (1, MetricUserType.SYSTEM)
    assert counter_map["debouncer.fame_edit.sent_ok"] == (1, MetricUserType.SYSTEM)

    # Matching fame emoji emits reaction.fast_path.passed
    from types import SimpleNamespace

    flush_mock.reset_mock()
    matching_payload = _make_payload(
        channel_id=444,
        message_id=123456,
        user_id=444,
        message_author_id=222,
        emoji=discord.PartialEmoji(name="⭐"),
        member_bot=False,
    )
    with (
        patch("handlers.fame.reactions.load_reaction_server_config", new=AsyncMock(return_value=cfg)),
        patch(
            "handlers.fame.reactions.resolve_fame_join_reaction",
            new=AsyncMock(return_value=SimpleNamespace(status="not_found")),
        ),
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock(return_value=None)),
    ):
        await handle_fame_reaction(bot=bot, payload=matching_payload)

    await collector.flush_once()
    assert flush_mock.await_args is not None
    counters_passed, _, _ = flush_mock.await_args.args
    assert {c.metric_key: c.delta for c in counters_passed}["reaction.fast_path.passed"] == 1

    # Self-reaction, bot-authored message reaction, and >24h old defame reaction drop in memory;
    # reactions added by the bot itself are silently ignored without inflating fast-path drops.
    flush_mock.reset_mock()
    cfg_with_defame = make_server_config(server_id=111, fame_emoji_id="⭐", defame_emoji_id="👎")
    bot_self_reaction = _make_payload(
        channel_id=444,
        message_id=123456,
        user_id=999,
        message_author_id=222,
        emoji=discord.PartialEmoji(name="👍"),
        member_bot=True,
    )
    self_reaction = _make_payload(
        channel_id=444,
        message_id=123456,
        user_id=222,
        message_author_id=222,
        emoji=discord.PartialEmoji(name="⭐"),
        member_bot=False,
    )
    bot_msg_reaction = _make_payload(
        channel_id=444,
        message_id=123456,
        user_id=444,
        message_author_id=999,
        emoji=discord.PartialEmoji(name="⭐"),
        member_bot=False,
    )
    old_defame_reaction = _make_payload(
        channel_id=444,
        message_id=123456,
        user_id=444,
        message_author_id=222,
        emoji=discord.PartialEmoji(name="👎"),
        member_bot=False,
    )
    with patch("handlers.fame.reactions.load_reaction_server_config", new=AsyncMock(return_value=cfg_with_defame)):
        await handle_fame_reaction(bot=bot, payload=bot_self_reaction)
        await handle_fame_reaction(bot=bot, payload=self_reaction)
        await handle_fame_reaction(bot=bot, payload=bot_msg_reaction)
        await handle_fame_reaction(bot=bot, payload=old_defame_reaction)

    # Out-of-order debouncer schedule (1 -> 3 -> 2) still counts 3 scheduled and 2 coalesced
    ooo_debouncer = FameMessageEditDebouncer(delay_seconds=0.01)
    u3 = FameReplyReactionUpdate(
        server_id=111,
        channel_id=444,
        reply_message_id=789,
        actor_id=222,
        display_target_ids=(333,),
        emoji_display="👍",
        join_count=3,
    )
    with patch(
        "handlers.fame.reactions.edit_fame_reply_message",
        new=AsyncMock(return_value=FameReplyEditOutcome.APPLIED),
    ):
        ooo_debouncer.schedule(bot=bot, update=u1)
        ooo_debouncer.schedule(bot=bot, update=u3)
        ooo_debouncer.schedule(bot=bot, update=u2)
        await asyncio.sleep(0.05)
    await ooo_debouncer.aclose()

    await collector.flush_once()
    assert flush_mock.await_args is not None
    counters_extra, _, _ = flush_mock.await_args.args
    extra_map = {c.metric_key: c.delta for c in counters_extra}
    assert extra_map["reaction.fast_path.dropped"] == 3
    assert "reaction.fast_path.passed" not in extra_map
    assert extra_map["debouncer.fame_edit.scheduled"] == 3
    assert extra_map["debouncer.fame_edit.coalesced"] == 2
    assert extra_map["debouncer.fame_edit.sent_ok"] == 1
