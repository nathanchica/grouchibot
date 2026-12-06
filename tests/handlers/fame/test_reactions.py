from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from handlers.fame.reactions import handle_fame_reaction
from services.fame.reactions import REACTION_FAME_MAX_AGE, ReactionFameResolution

_UNSET = object()


def _make_bot(*, bot_id: int | None = 999, guild: MagicMock | None = None) -> MagicMock:
    bot = MagicMock(spec=discord.Client)
    if bot_id is None:
        bot.user = None
    else:
        bot.user = MagicMock(spec=discord.ClientUser)
        bot.user.id = bot_id
    bot.get_guild = MagicMock(return_value=guild)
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
        {"message_id": discord.utils.time_snowflake(datetime.now(UTC) - REACTION_FAME_MAX_AGE - timedelta(minutes=1))},
        {"emoji": None},
        {"emoji": discord.PartialEmoji(name="   ")},
        {"user_id": 999},
        {"message_author_id": 999},
        {"member_bot": True},
        {"member_system": True},
        {"user_id": 222, "message_author_id": 222},
    ],
)
async def test_handle_fame_reaction_early_guards_skip_service_calls(payload_kwargs: dict[str, object]):
    bot = _make_bot(bot_id=999)
    db = MagicMock()
    payload = _make_payload(**payload_kwargs)  # type: ignore[arg-type]

    with (
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock()) as mock_delta,
        patch("handlers.fame.reactions.is_bot_or_unresolvable", new=AsyncMock()) as mock_bot_check,
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock()) as mock_author,
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record,
    ):
        await handle_fame_reaction(bot=bot, db=db, payload=payload)

    mock_delta.assert_not_awaited()
    mock_bot_check.assert_not_awaited()
    mock_author.assert_not_awaited()
    mock_record.assert_not_awaited()


async def test_handle_fame_reaction_accepts_message_at_exact_24h_boundary():
    guild = MagicMock(spec=discord.Guild)
    bot = _make_bot(guild=guild)
    db = MagicMock()
    msg_id = discord.utils.time_snowflake(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    exact_boundary_now = discord.utils.snowflake_time(msg_id) + REACTION_FAME_MAX_AGE
    payload = _make_payload(message_id=msg_id)

    mock_datetime = MagicMock(wraps=datetime)
    mock_datetime.now.return_value = exact_boundary_now

    with (
        patch("handlers.fame.reactions.datetime", mock_datetime),
        patch(
            "handlers.fame.reactions.resolve_reaction_fame_delta",
            new=AsyncMock(return_value=ReactionFameResolution(delta=1, reactor_verified=True)),
        ),
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock(return_value=333)),
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record,
    ):
        await handle_fame_reaction(bot=bot, db=db, payload=payload)

    mock_record.assert_awaited_once_with(
        db=db,
        server_id="111",
        giver_id=222,
        receiver_id=333,
        message_id=msg_id,
        delta=1,
    )


async def test_handle_fame_reaction_skips_when_delta_is_none():
    guild = MagicMock(spec=discord.Guild)
    bot = _make_bot(guild=guild)
    db = MagicMock()
    payload = _make_payload()

    with (
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock(return_value=None)) as mock_delta,
        patch("handlers.fame.reactions.is_bot_or_unresolvable", new=AsyncMock()) as mock_bot_check,
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock()) as mock_author,
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record,
    ):
        await handle_fame_reaction(bot=bot, db=db, payload=payload)

    mock_delta.assert_awaited_once_with(
        db=db,
        server_id="111",
        user_id=222,
        reaction_emoji="777",
        reactor=payload.member,
        guild=guild,
    )
    mock_bot_check.assert_not_awaited()
    mock_author.assert_not_awaited()
    mock_record.assert_not_awaited()


async def test_handle_fame_reaction_checks_uncached_reactor_only_when_member_missing():
    guild = MagicMock(spec=discord.Guild)
    bot = _make_bot(guild=guild)
    db = MagicMock()
    payload = _make_payload(member_bot=None)

    with (
        patch(
            "handlers.fame.reactions.resolve_reaction_fame_delta",
            new=AsyncMock(return_value=ReactionFameResolution(delta=1, reactor_verified=False)),
        ),
        patch("handlers.fame.reactions.is_bot_or_unresolvable", new=AsyncMock(return_value=True)) as mock_bot_check,
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock()) as mock_author,
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record,
    ):
        await handle_fame_reaction(bot=bot, db=db, payload=payload)

    mock_bot_check.assert_awaited_once_with(bot=bot, guild=guild, user_id=222)
    mock_author.assert_not_awaited()
    mock_record.assert_not_awaited()

    with (
        patch(
            "handlers.fame.reactions.resolve_reaction_fame_delta",
            new=AsyncMock(return_value=ReactionFameResolution(delta=1, reactor_verified=False)),
        ),
        patch("handlers.fame.reactions.is_bot_or_unresolvable", new=AsyncMock(return_value=False)) as mock_bot_check,
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock(return_value=333)),
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record,
    ):
        await handle_fame_reaction(bot=bot, db=db, payload=payload)

    mock_bot_check.assert_awaited_once_with(bot=bot, guild=guild, user_id=222)
    mock_record.assert_awaited_once()

    # When resolve_reaction_fame_delta already verified the reactor, skip redundant is_bot_or_unresolvable call.
    with (
        patch(
            "handlers.fame.reactions.resolve_reaction_fame_delta",
            new=AsyncMock(return_value=ReactionFameResolution(delta=1, reactor_verified=True)),
        ),
        patch("handlers.fame.reactions.is_bot_or_unresolvable", new=AsyncMock()) as mock_bot_check,
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock(return_value=333)),
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record,
    ):
        await handle_fame_reaction(bot=bot, db=db, payload=payload)

    mock_bot_check.assert_not_awaited()
    mock_record.assert_awaited_once()


@pytest.mark.parametrize("resolved_author_id", [None, 222])
async def test_handle_fame_reaction_skips_when_author_missing_or_self(resolved_author_id: int | None):
    guild = MagicMock(spec=discord.Guild)
    bot = _make_bot(guild=guild)
    db = MagicMock()
    payload = _make_payload(user_id=222, message_author_id=None)

    with (
        patch(
            "handlers.fame.reactions.resolve_reaction_fame_delta",
            new=AsyncMock(return_value=ReactionFameResolution(delta=1, reactor_verified=True)),
        ),
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock(return_value=resolved_author_id)),
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record,
    ):
        await handle_fame_reaction(bot=bot, db=db, payload=payload)

    mock_record.assert_not_awaited()


@pytest.mark.parametrize(
    ("bot_id", "emoji", "expected_emoji_str", "delta"),
    [
        (999, discord.PartialEmoji(name="plusfame", id=777), "777", 1),
        (None, discord.PartialEmoji(name="👎"), "👎", -1),
    ],
)
async def test_handle_fame_reaction_records_fame_with_and_without_bot_user(
    bot_id: int | None,
    emoji: discord.PartialEmoji,
    expected_emoji_str: str,
    delta: int,
):
    guild = MagicMock(spec=discord.Guild)
    bot = _make_bot(bot_id=bot_id, guild=guild)
    db = MagicMock()
    payload = _make_payload(emoji=emoji)

    with (
        patch(
            "handlers.fame.reactions.resolve_reaction_fame_delta",
            new=AsyncMock(return_value=ReactionFameResolution(delta=delta, reactor_verified=True)),
        ) as mock_delta,
        patch("handlers.fame.reactions.is_bot_or_unresolvable", new=AsyncMock()) as mock_bot_check,
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock(return_value=333)) as mock_author,
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record,
    ):
        await handle_fame_reaction(bot=bot, db=db, payload=payload)

    mock_delta.assert_awaited_once_with(
        db=db,
        server_id="111",
        user_id=222,
        reaction_emoji=expected_emoji_str,
        reactor=payload.member,
        guild=guild,
    )
    mock_bot_check.assert_not_awaited()
    mock_author.assert_awaited_once_with(bot=bot, payload=payload, guild=guild)
    mock_record.assert_awaited_once_with(
        db=db,
        server_id="111",
        giver_id=222,
        receiver_id=333,
        message_id=payload.message_id,
        delta=delta,
    )
