from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from utils.user import is_bot_or_unresolvable, resolve_reaction_author_id


def _make_bot(
    *,
    guild: MagicMock | None = None,
    cached_user: MagicMock | None = None,
    fetched_user: MagicMock | None = None,
    fetch_user_exc: Exception | None = None,
    channel: MagicMock | None = None,
    partial_channel: MagicMock | None = None,
) -> MagicMock:
    bot = MagicMock()
    bot.get_guild.return_value = guild
    bot.get_user.return_value = cached_user
    if fetch_user_exc is not None:
        bot.fetch_user = AsyncMock(side_effect=fetch_user_exc)
    else:
        bot.fetch_user = AsyncMock(return_value=fetched_user)
    bot.get_channel.return_value = channel
    bot.get_partial_messageable.return_value = partial_channel
    return bot


def _make_payload(
    *,
    guild_id: int | None = 111,
    channel_id: int = 444,
    message_id: int = 555,
    user_id: int = 222,
    message_author_id: int | None = 333,
) -> MagicMock:
    payload = MagicMock()
    payload.guild_id = guild_id
    payload.channel_id = channel_id
    payload.message_id = message_id
    payload.user_id = user_id
    payload.message_author_id = message_author_id
    return payload


@pytest.mark.parametrize("is_bot", [False, True])
async def test_is_bot_or_unresolvable_uses_cached_guild_member_first(is_bot: bool):
    guild = MagicMock()
    guild.get_member.return_value = MagicMock(id=333, bot=is_bot)
    bot = _make_bot(guild=guild)

    result = await is_bot_or_unresolvable(bot=bot, guild=guild, user_id=333)

    assert result is is_bot
    guild.get_member.assert_called_once_with(333)
    bot.get_user.assert_not_called()
    bot.fetch_user.assert_not_called()


@pytest.mark.parametrize("is_bot", [False, True])
async def test_is_bot_or_unresolvable_falls_back_to_cached_user(is_bot: bool):
    bot = _make_bot(cached_user=MagicMock(id=333, bot=is_bot))

    result = await is_bot_or_unresolvable(bot=bot, guild=None, user_id=333)

    assert result is is_bot
    bot.get_user.assert_called_once_with(333)
    bot.fetch_user.assert_not_called()


@pytest.mark.parametrize("is_bot", [False, True])
async def test_is_bot_or_unresolvable_fetches_uncached_user(is_bot: bool):
    bot = _make_bot(fetched_user=MagicMock(id=333, bot=is_bot))

    result = await is_bot_or_unresolvable(bot=bot, guild=None, user_id=333)

    assert result is is_bot
    bot.fetch_user.assert_awaited_once_with(333)


@pytest.mark.parametrize(
    "fetch_exc",
    [
        discord.NotFound(MagicMock(status=404, reason="Not Found"), {"code": 0, "message": "Unknown"}),
        discord.HTTPException(MagicMock(status=500, reason="Error"), {"code": 0, "message": "Server Error"}),
    ],
)
async def test_is_bot_or_unresolvable_fails_closed_on_fetch_errors(fetch_exc: Exception):
    bot = _make_bot(fetch_user_exc=fetch_exc)

    result = await is_bot_or_unresolvable(bot=bot, guild=None, user_id=333)

    assert result is True


async def test_resolve_reaction_author_id_resolves_human_author_via_guild_lookup():
    guild = MagicMock()
    guild.get_member.return_value = MagicMock(id=333, bot=False)
    bot = _make_bot(guild=guild)
    payload = _make_payload(user_id=222, message_author_id=333)

    author_id = await resolve_reaction_author_id(bot=bot, payload=payload)

    assert author_id == 333
    bot.get_guild.assert_called_once_with(111)
    guild.get_member.assert_called_once_with(333)


async def test_resolve_reaction_author_id_rejects_self_without_lookup():
    bot = _make_bot()
    payload = _make_payload(user_id=222, message_author_id=222)

    author_id = await resolve_reaction_author_id(bot=bot, payload=payload)

    assert author_id is None
    bot.fetch_user.assert_not_called()


@pytest.mark.parametrize(
    ("cached_user", "fetched_user", "fetch_exc"),
    [
        (MagicMock(id=333, bot=True), None, None),
        (None, MagicMock(id=333, bot=True), None),
        (
            None,
            None,
            discord.NotFound(MagicMock(status=404, reason="Not Found"), {"code": 0, "message": "Unknown"}),
        ),
        (
            None,
            None,
            discord.HTTPException(MagicMock(status=500, reason="Error"), {"code": 0, "message": "Server Error"}),
        ),
    ],
)
async def test_resolve_reaction_author_id_rejects_bot_or_unresolvable_author(
    cached_user: MagicMock | None,
    fetched_user: MagicMock | None,
    fetch_exc: Exception | None,
):
    bot = _make_bot(
        cached_user=cached_user,
        fetched_user=fetched_user,
        fetch_user_exc=fetch_exc,
    )
    payload = _make_payload(user_id=222, message_author_id=333)

    author_id = await resolve_reaction_author_id(bot=bot, payload=payload)

    assert author_id is None


@pytest.mark.parametrize("use_partial_channel", [False, True])
async def test_resolve_reaction_author_id_falls_back_to_fetch_message(use_partial_channel: bool):
    mock_message = MagicMock()
    mock_message.webhook_id = None
    mock_message.author = MagicMock(id=333, bot=False)
    mock_channel = MagicMock()
    mock_channel.fetch_message = AsyncMock(return_value=mock_message)

    bot = _make_bot(
        channel=None if use_partial_channel else mock_channel,
        partial_channel=mock_channel if use_partial_channel else None,
    )
    payload = _make_payload(guild_id=111, channel_id=444, message_id=555, user_id=222, message_author_id=None)

    author_id = await resolve_reaction_author_id(bot=bot, payload=payload)

    assert author_id == 333
    if use_partial_channel:
        bot.get_partial_messageable.assert_called_once_with(444, guild_id=111)
    mock_channel.fetch_message.assert_awaited_once_with(555)


async def test_resolve_reaction_author_id_returns_none_when_channel_not_messageable():
    non_messageable = object()
    bot = _make_bot(channel=non_messageable)  # type: ignore[arg-type]
    payload = _make_payload(message_author_id=None)

    author_id = await resolve_reaction_author_id(bot=bot, payload=payload)

    assert author_id is None


@pytest.mark.parametrize(
    ("author_id", "author_bot", "webhook_id", "fetch_exc"),
    [
        (222, False, None, None),
        (333, True, None, None),
        (333, False, 88888, None),
        (
            333,
            False,
            None,
            discord.Forbidden(MagicMock(status=403, reason="Forbidden"), {"code": 0, "message": "Forbidden"}),
        ),
        (
            333,
            False,
            None,
            discord.NotFound(MagicMock(status=404, reason="Not Found"), {"code": 0, "message": "Unknown"}),
        ),
        (
            333,
            False,
            None,
            discord.HTTPException(MagicMock(status=500, reason="Error"), {"code": 0, "message": "Error"}),
        ),
    ],
)
async def test_resolve_reaction_author_id_fallback_rejects_ineligible_and_errors(
    author_id: int,
    author_bot: bool,
    webhook_id: int | None,
    fetch_exc: Exception | None,
):
    mock_channel = MagicMock()
    if fetch_exc is not None:
        mock_channel.fetch_message = AsyncMock(side_effect=fetch_exc)
    else:
        mock_message = MagicMock()
        mock_message.webhook_id = webhook_id
        mock_message.author = MagicMock(id=author_id, bot=author_bot)
        mock_channel.fetch_message = AsyncMock(return_value=mock_message)

    bot = _make_bot(channel=mock_channel)
    payload = _make_payload(user_id=222, message_author_id=None)

    resolved_id = await resolve_reaction_author_id(bot=bot, payload=payload)

    assert resolved_id is None
