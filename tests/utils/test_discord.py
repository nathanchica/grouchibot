from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from utils.discord import (
    GuildChannelSelectionResult,
    GuildChannelStatus,
    GuildLookupStatus,
    channel_belongs_to_guild,
    extract_channel_guild_ids,
    extract_reaction_emoji,
    is_thread_channel,
    is_transient_discord_http_error,
    resolve_cached_guild,
    resolve_guild_channel,
    validate_guild_channel_selection,
)


def _make_http_exception(*, status: object, message: str = "http err") -> discord.HTTPException:
    response = SimpleNamespace(status=status, reason="err")
    return discord.HTTPException(response=response, message=message)  # type: ignore[arg-type]


def test_is_transient_discord_http_error() -> None:
    assert is_transient_discord_http_error(err=None) is False
    assert is_transient_discord_http_error(err=RuntimeError("boom")) is False
    not_found = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "nf")  # type: ignore[arg-type]
    forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "fb")  # type: ignore[arg-type]
    assert is_transient_discord_http_error(err=not_found) is False
    assert is_transient_discord_http_error(err=forbidden) is False

    assert is_transient_discord_http_error(err=_make_http_exception(status=429)) is True
    assert is_transient_discord_http_error(err=_make_http_exception(status=500)) is True
    assert is_transient_discord_http_error(err=_make_http_exception(status=503)) is True
    assert is_transient_discord_http_error(err=_make_http_exception(status=None)) is True
    assert is_transient_discord_http_error(err=_make_http_exception(status=True)) is True
    assert is_transient_discord_http_error(err=_make_http_exception(status=400)) is False
    assert is_transient_discord_http_error(err=_make_http_exception(status=404)) is False


def test_resolve_cached_guild() -> None:
    available_guild = MagicMock(spec=discord.Guild, id=111)
    available_guild.unavailable = False
    outage_guild = MagicMock(spec=discord.Guild, id=222)
    outage_guild.unavailable = True

    bot = MagicMock(spec=discord.Client)
    bot.get_guild.side_effect = {111: available_guild, 222: outage_guild}.get

    res_ok = resolve_cached_guild(bot=bot, guild_id=111)
    assert res_ok.status is GuildLookupStatus.AVAILABLE
    assert res_ok.is_available is True
    assert res_ok.guild is available_guild

    res_outage = resolve_cached_guild(bot=bot, guild_id=222)
    assert res_outage.status is GuildLookupStatus.UNAVAILABLE
    assert res_outage.is_available is False
    assert res_outage.guild is outage_guild

    res_missing = resolve_cached_guild(bot=bot, guild_id=333)
    assert res_missing.status is GuildLookupStatus.MISSING
    assert res_missing.is_available is False
    assert res_missing.guild is None


def test_is_thread_channel() -> None:
    assert is_thread_channel(channel=MagicMock(spec=discord.Thread)) is True
    assert is_thread_channel(channel=SimpleNamespace(type=discord.ChannelType.public_thread)) is True
    assert is_thread_channel(channel=SimpleNamespace(type=discord.ChannelType.private_thread)) is True
    assert is_thread_channel(channel=SimpleNamespace(type=discord.ChannelType.news_thread)) is True
    assert is_thread_channel(channel=SimpleNamespace(type=discord.ChannelType.text)) is False
    assert is_thread_channel(channel=SimpleNamespace(type=discord.ChannelType.category)) is False


def test_extract_channel_guild_ids_and_belongs_to_guild() -> None:
    ch = SimpleNamespace(guild_id=111, guild=SimpleNamespace(id=111))
    assert extract_channel_guild_ids(channel=ch) == (111, 111)
    assert channel_belongs_to_guild(channel=ch, guild_id=111, require_guild_id=True) is True
    assert channel_belongs_to_guild(channel=ch, guild_id=222, require_guild_id=False) is False

    no_id_ch = SimpleNamespace(guild_id=True, guild=SimpleNamespace(id=False))
    assert extract_channel_guild_ids(channel=no_id_ch) == ()
    assert channel_belongs_to_guild(channel=no_id_ch, guild_id=111, require_guild_id=False) is True
    assert channel_belongs_to_guild(channel=no_id_ch, guild_id=111, require_guild_id=True) is False

    dm_ch = MagicMock(spec=discord.DMChannel)
    assert channel_belongs_to_guild(channel=dm_ch, guild_id=111) is False


async def test_resolve_guild_channel_cache_rest_and_validation() -> None:
    cached_thread = MagicMock(spec=discord.Thread)
    cached_thread.guild = SimpleNamespace(id=111)
    cached_thread.send = AsyncMock()
    guild = MagicMock(spec=discord.Guild, id=111)
    guild.get_channel_or_thread.return_value = cached_thread
    guild.fetch_channel = AsyncMock()

    res_cached = await resolve_guild_channel(guild=guild, channel_id=555)
    assert res_cached.is_ok is True
    assert res_cached.messageable_channel is cached_thread
    guild.fetch_channel.assert_not_awaited()

    # Prefers bot.fetch_channel over guild.fetch_channel on cache miss.
    miss_guild = MagicMock(spec=discord.Guild, id=111)
    miss_guild.get_channel_or_thread.return_value = None
    miss_guild.fetch_channel = AsyncMock()
    fetched_ch = SimpleNamespace(guild=SimpleNamespace(id=111), send=AsyncMock())
    bot = MagicMock(spec=discord.Client)
    bot.fetch_channel = AsyncMock(return_value=fetched_ch)

    res_bot_fetch = await resolve_guild_channel(guild=miss_guild, channel_id=555, bot=bot)
    assert res_bot_fetch.is_ok is True
    assert res_bot_fetch.channel is fetched_ch
    bot.fetch_channel.assert_awaited_once_with(555)
    miss_guild.fetch_channel.assert_not_awaited()

    # Error mappings.
    miss_guild.fetch_channel = AsyncMock(
        side_effect=discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "nf")  # type: ignore[arg-type]
    )
    assert (await resolve_guild_channel(guild=miss_guild, channel_id=555)).status is GuildChannelStatus.NOT_FOUND

    miss_guild.fetch_channel = AsyncMock(
        side_effect=discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "fb")  # type: ignore[arg-type]
    )
    assert (await resolve_guild_channel(guild=miss_guild, channel_id=555)).status is GuildChannelStatus.FORBIDDEN

    miss_guild.fetch_channel = AsyncMock(side_effect=discord.InvalidData("bad"))
    assert (await resolve_guild_channel(guild=miss_guild, channel_id=555)).status is GuildChannelStatus.INVALID_DATA

    miss_guild.fetch_channel = AsyncMock(side_effect=_make_http_exception(status=503))
    res_503 = await resolve_guild_channel(guild=miss_guild, channel_id=555)
    assert res_503.status is GuildChannelStatus.TRANSIENT_ERROR
    assert res_503.is_transient_error is True

    miss_guild.fetch_channel = AsyncMock(side_effect=_make_http_exception(status=400))
    res_400 = await resolve_guild_channel(guild=miss_guild, channel_id=555)
    assert res_400.status is GuildChannelStatus.HTTP_ERROR
    assert res_400.is_transient_error is False

    # Post-checks: non-messageable and wrong guild.
    category = MagicMock(spec=discord.CategoryChannel)
    miss_guild.get_channel_or_thread.return_value = category
    assert (await resolve_guild_channel(guild=miss_guild, channel_id=555)).status is GuildChannelStatus.NOT_MESSAGEABLE
    assert (
        await resolve_guild_channel(
            guild=miss_guild,
            channel_id=555,
            require_messageable=False,
            require_guild_id=False,
        )
    ).status is GuildChannelStatus.OK

    foreign_ch = SimpleNamespace(guild=SimpleNamespace(id=999), send=AsyncMock())
    miss_guild.get_channel_or_thread.return_value = foreign_ch
    assert (await resolve_guild_channel(guild=miss_guild, channel_id=555)).status is GuildChannelStatus.WRONG_GUILD

    no_guild_ch = SimpleNamespace(send=AsyncMock())
    miss_guild.get_channel_or_thread.return_value = no_guild_ch
    assert (
        await resolve_guild_channel(guild=miss_guild, channel_id=555, require_guild_id=True)
    ).status is GuildChannelStatus.WRONG_GUILD


def test_validate_guild_channel_selection() -> None:
    allowed = (discord.ChannelType.text, discord.ChannelType.private_thread)
    assert validate_guild_channel_selection(channel=None, guild_id=111, allowed_types=allowed) == (
        GuildChannelSelectionResult(is_valid=True, channel_id=None)
    )

    bad_guild_ids: tuple[Any, ...] = (True, 0, -5, 111.5, float("nan"), "111", None)
    for bad_guild_id in bad_guild_ids:
        with pytest.raises(ValueError, match="guild_id"):
            validate_guild_channel_selection(
                channel=None,
                guild_id=bad_guild_id,
                allowed_types=allowed,
            )

    assert validate_guild_channel_selection(
        channel=SimpleNamespace(id=True, guild_id=111, type=discord.ChannelType.text),
        guild_id=111,
        allowed_types=allowed,
    ) == GuildChannelSelectionResult(is_valid=False, channel_id=None)

    assert validate_guild_channel_selection(
        channel=SimpleNamespace(id=777, guild_id=222, type=discord.ChannelType.text),
        guild_id=111,
        allowed_types=allowed,
    ) == GuildChannelSelectionResult(is_valid=False, channel_id=777)

    assert validate_guild_channel_selection(
        channel=SimpleNamespace(id=777, type=discord.ChannelType.text),
        guild_id=111,
        allowed_types=allowed,
    ) == GuildChannelSelectionResult(is_valid=False, channel_id=777)

    assert validate_guild_channel_selection(
        channel=SimpleNamespace(id=777, guild_id=111, type=discord.ChannelType.voice),
        guild_id=111,
        allowed_types=allowed,
    ) == GuildChannelSelectionResult(is_valid=False, channel_id=777)

    assert validate_guild_channel_selection(
        channel=SimpleNamespace(id=777, guild_id=111, type=discord.ChannelType.private_thread),
        guild_id=111,
        allowed_types=allowed,
    ) == GuildChannelSelectionResult(is_valid=True, channel_id=777)


@pytest.mark.parametrize(
    ("emoji", "expected"),
    [
        (discord.PartialEmoji(name="⭐"), "⭐"),
        (discord.PartialEmoji(name="⭐️"), "⭐️"),
        (discord.PartialEmoji(name="plusfame", id=123456789012345678), "123456789012345678"),
        (discord.PartialEmoji(name="party", id=987654321, animated=True), "987654321"),
        (" ⭐ ", "⭐"),
        ("   ", None),
        (None, None),
    ],
)
def test_extract_reaction_emoji_handles_partial_emoji_and_edge_cases(
    emoji: discord.PartialEmoji | str | None,
    expected: str | None,
) -> None:
    payload = MagicMock()
    payload.emoji = emoji
    assert extract_reaction_emoji(payload=payload) == expected


def test_extract_reaction_emoji_handles_missing_attr_and_blank_or_non_string_name() -> None:
    assert extract_reaction_emoji(payload=MagicMock(spec=[])) is None

    blank_name = MagicMock()
    blank_name.emoji = MagicMock(id=None)
    blank_name.emoji.name = "   "
    assert extract_reaction_emoji(payload=blank_name) is None

    non_str_name = MagicMock()
    non_str_name.emoji = MagicMock(id=None)
    non_str_name.emoji.name = None
    assert extract_reaction_emoji(payload=non_str_name) is None
