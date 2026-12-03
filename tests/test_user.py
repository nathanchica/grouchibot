import asyncio
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ext import commands

from utils.user import (
    USER_BOT_CACHE_TTL_SECONDS,
    clear_display_name_cache,
    clear_user_bot_cache,
    extract_user_id,
    is_bot_or_system_user,
    is_bot_or_unresolvable,
    resolve_cached_display_names,
    resolve_display_names,
    resolve_guild_member,
    resolve_reaction_author_id,
    resolve_user_id,
)


def _make_bot(
    *,
    guild: MagicMock | None = None,
    cached_user: MagicMock | None = None,
    fetched_user: MagicMock | None = None,
    fetch_user_exc: Exception | None = None,
    channel: MagicMock | None = None,
    partial_channel: MagicMock | None = None,
    cached_messages: list[MagicMock] | discord.utils.SequenceProxy[MagicMock] | None = None,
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
    if cached_messages is not None:
        bot.cached_messages = cached_messages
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


@pytest.mark.parametrize(
    ("fetched_user", "fetch_exc", "expected"),
    [
        (MagicMock(id=333, bot=False), None, False),
        (MagicMock(id=333, bot=True), None, True),
        (
            None,
            discord.NotFound(MagicMock(status=404, reason="Not Found"), {"code": 0, "message": "Unknown"}),
            True,
        ),
    ],
)
async def test_is_bot_or_unresolvable_caches_fetch_and_not_found_within_ttl(
    fetched_user: MagicMock | None,
    fetch_exc: Exception | None,
    expected: bool,
):
    clear_user_bot_cache()
    bot = _make_bot(fetched_user=fetched_user, fetch_user_exc=fetch_exc)

    first = await is_bot_or_unresolvable(bot=bot, guild=None, user_id=333)
    second = await is_bot_or_unresolvable(bot=bot, guild=None, user_id=333)

    assert first is expected
    assert second is expected
    bot.fetch_user.assert_awaited_once_with(333)


async def test_is_bot_or_unresolvable_coalesces_concurrent_fetch_misses():
    clear_user_bot_cache()
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_fetch_user(_user_id: int):
        started.set()
        await release.wait()
        return MagicMock(id=333, bot=False)

    bot = _make_bot()
    bot.fetch_user = AsyncMock(side_effect=slow_fetch_user)

    task1 = asyncio.create_task(is_bot_or_unresolvable(bot=bot, guild=None, user_id=333))
    await started.wait()
    task2 = asyncio.create_task(is_bot_or_unresolvable(bot=bot, guild=None, user_id=333))
    release.set()

    res1, res2 = await asyncio.gather(task1, task2)

    assert res1 is False
    assert res2 is False
    bot.fetch_user.assert_awaited_once_with(333)


async def test_is_bot_or_unresolvable_does_not_cache_transient_http_errors():
    clear_user_bot_cache()
    bot = _make_bot()
    bot.fetch_user = AsyncMock(
        side_effect=[
            discord.HTTPException(MagicMock(status=500, reason="Error"), {"code": 0, "message": "Server Error"}),
            MagicMock(id=333, bot=False),
        ]
    )

    first = await is_bot_or_unresolvable(bot=bot, guild=None, user_id=333)
    second = await is_bot_or_unresolvable(bot=bot, guild=None, user_id=333)

    assert first is True
    assert second is False
    assert bot.fetch_user.await_count == 2


async def test_is_bot_or_unresolvable_expires_after_ttl_and_clear_cache(monkeypatch):
    clear_user_bot_cache()
    loop = asyncio.get_running_loop()
    orig_call_later = loop.call_later
    scheduled: list[tuple[float, object, tuple[object, ...]]] = []

    def spy_call_later(delay, callback, *args, context=None):
        scheduled.append((delay, callback, args))
        return orig_call_later(delay, callback, *args, context=context)

    monkeypatch.setattr(loop, "call_later", spy_call_later)

    bot = _make_bot()
    bot.fetch_user = AsyncMock(
        side_effect=[
            MagicMock(id=333, bot=False),
            MagicMock(id=333, bot=True),
            MagicMock(id=333, bot=False),
        ]
    )

    first = await is_bot_or_unresolvable(bot=bot, guild=None, user_id=333)
    assert first is False
    assert len(scheduled) == 1
    delay, callback, args = scheduled[0]
    assert delay == USER_BOT_CACHE_TTL_SECONDS

    callback(*args)  # type: ignore[operator]

    second = await is_bot_or_unresolvable(bot=bot, guild=None, user_id=333)
    assert second is True
    assert bot.fetch_user.await_count == 2

    clear_user_bot_cache()
    third = await is_bot_or_unresolvable(bot=bot, guild=None, user_id=333)
    assert third is False
    assert bot.fetch_user.await_count == 3


@pytest.mark.parametrize("message_author_id", [333, None])
async def test_resolve_reaction_author_id_uses_cached_message_without_rest_calls(
    message_author_id: int | None,
):
    cached_message = MagicMock(id=555, webhook_id=None)
    cached_message.author = MagicMock(id=333, bot=False)
    other_message = MagicMock(id=999, webhook_id=None)
    other_message.author = MagicMock(id=444, bot=False)

    mock_channel = MagicMock()
    mock_channel.fetch_message = AsyncMock()
    bot = _make_bot(
        channel=mock_channel,
        cached_messages=discord.utils.SequenceProxy([other_message, cached_message]),
    )
    payload = _make_payload(message_id=555, user_id=222, message_author_id=message_author_id)

    author_id = await resolve_reaction_author_id(bot=bot, payload=payload)

    assert author_id == 333
    bot.fetch_user.assert_not_called()
    mock_channel.fetch_message.assert_not_called()


@pytest.mark.parametrize(
    ("author_id", "author_bot", "webhook_id", "payload_author_id"),
    [
        (222, False, None, 222),
        (222, False, None, None),
        (333, True, None, 333),
        (333, True, None, None),
        (888, True, 888, 888),
        (888, False, 888, 888),
        (888, False, 888, None),
    ],
)
async def test_resolve_reaction_author_id_rejects_ineligible_cached_message_without_rest_calls(
    author_id: int,
    author_bot: bool,
    webhook_id: int | None,
    payload_author_id: int | None,
):
    cached_message = MagicMock(id=555, webhook_id=webhook_id)
    cached_message.author = MagicMock(id=author_id, bot=author_bot)

    mock_channel = MagicMock()
    mock_channel.fetch_message = AsyncMock()
    bot = _make_bot(channel=mock_channel, cached_messages=[cached_message])
    payload = _make_payload(message_id=555, user_id=222, message_author_id=payload_author_id)

    author_id_resolved = await resolve_reaction_author_id(bot=bot, payload=payload)

    assert author_id_resolved is None
    bot.fetch_user.assert_not_called()
    mock_channel.fetch_message.assert_not_called()


@pytest.mark.parametrize(
    ("user", "expected"),
    [
        (MagicMock(bot=False, system=False), False),
        (MagicMock(bot=False), False),
        (MagicMock(bot=True, system=False), True),
        (MagicMock(bot=False, system=True), True),
        (object(), False),
    ],
)
def test_is_bot_or_system_user(user: object, expected: bool):
    assert is_bot_or_system_user(user) is expected


async def test_is_bot_or_unresolvable_rejects_system_users_across_lookups():
    clear_user_bot_cache()

    guild = MagicMock()
    guild.get_member.return_value = MagicMock(id=333, bot=False, system=True)
    assert await is_bot_or_unresolvable(bot=_make_bot(guild=guild), guild=guild, user_id=333) is True

    cached_bot = _make_bot(cached_user=MagicMock(id=333, bot=False, system=True))
    assert await is_bot_or_unresolvable(bot=cached_bot, guild=None, user_id=333) is True

    fetched_bot = _make_bot(fetched_user=MagicMock(id=333, bot=False, system=True))
    assert await is_bot_or_unresolvable(bot=fetched_bot, guild=None, user_id=333) is True
    assert await is_bot_or_unresolvable(bot=fetched_bot, guild=None, user_id=333) is True
    fetched_bot.fetch_user.assert_awaited_once_with(333)


async def test_resolve_reaction_author_id_rejects_system_message_author():
    cached_msg = MagicMock(id=555, webhook_id=None)
    cached_msg.author = MagicMock(id=333, bot=False, system=True)
    bot_with_cache = _make_bot(cached_messages=[cached_msg])
    assert (
        await resolve_reaction_author_id(
            bot=bot_with_cache,
            payload=_make_payload(message_id=555, user_id=222, message_author_id=333),
        )
        is None
    )

    fetched_msg = MagicMock(id=555, webhook_id=None)
    fetched_msg.author = MagicMock(id=333, bot=False, system=True)
    mock_channel = MagicMock()
    mock_channel.fetch_message = AsyncMock(return_value=fetched_msg)
    bot_with_channel = _make_bot(channel=mock_channel)
    assert (
        await resolve_reaction_author_id(
            bot=bot_with_channel,
            payload=_make_payload(message_id=555, user_id=222, message_author_id=None),
        )
        is None
    )


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("123456789012345678", 123456789012345678),
        ("  123456789012345678  ", 123456789012345678),
        ("<@123456789012345678>", 123456789012345678),
        ("<@!123456789012345678>", 123456789012345678),
        ("  <@!123456789012345678>  ", 123456789012345678),
        ("", None),
        ("   ", None),
        ("12345", None),
        ("<@123456789012345678", None),
        ("123456789012345678>", None),
        ("<@&123456789012345678>", None),
        ("<#123456789012345678>", None),
        ("Jake Smith", None),
    ],
)
def test_extract_user_id(token: str, expected: int | None):
    assert extract_user_id(token=token) == expected


def _make_member_context(
    *,
    guild: MagicMock | None,
    intents: discord.Intents | None = None,
) -> MagicMock:
    bot = MagicMock(spec=commands.Bot)
    bot.intents = intents if intents is not None else discord.Intents.default()
    ctx = MagicMock(spec=commands.Context)
    ctx.bot = bot
    ctx.guild = guild
    ctx.message = MagicMock(spec=discord.Message)
    ctx.message.mentions = []
    ctx._state = MagicMock()
    ctx._state._users = {}
    return ctx


def _make_member_guild(*, members: list[MagicMock] | None = None) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = 111000000000000001
    guild._state = MagicMock()
    guild._state.member_cache_flags = discord.MemberCacheFlags.none()
    member_map = {member.id: member for member in (members or [])}
    guild.get_member = MagicMock(side_effect=lambda mid: member_map.get(mid))
    guild.get_member_named = MagicMock(
        side_effect=lambda name: next((m for m in member_map.values() if m.display_name == name), None)
    )
    guild.query_members = AsyncMock(side_effect=TimeoutError("gateway chunk timeout"))
    guild.fetch_member = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Not found"))
    return guild


async def test_resolve_guild_member_without_members_intent():
    target_id = 333000000000000002
    departed_id = 999888777666555444

    # No guild or blank token exits early
    assert await resolve_guild_member(context=_make_member_context(guild=None), token=str(target_id)) is None
    guild = _make_member_guild()
    assert await resolve_guild_member(context=_make_member_context(guild=guild), token="   ") is None

    # Cached member via get_member resolves immediately
    cached_member = MagicMock(spec=discord.Member, id=target_id, display_name="Jake")
    cached_guild = _make_member_guild(members=[cached_member])
    assert (
        await resolve_guild_member(
            context=_make_member_context(guild=cached_guild),
            token=f"<@{target_id}>",
        )
        is cached_member
    )
    cached_guild.fetch_member.assert_not_awaited()
    cached_guild.query_members.assert_not_awaited()

    # Cached member via get_member_named resolves immediately
    assert await resolve_guild_member(context=_make_member_context(guild=cached_guild), token="Jake") is cached_member
    cached_guild.query_members.assert_not_awaited()

    # Uncached member in message.mentions resolves locally without REST or gateway calls
    ctx = _make_member_context(guild=guild)
    mentioned_member = MagicMock(spec=discord.Member, id=target_id)
    ctx.message.mentions = [mentioned_member]
    assert await resolve_guild_member(context=ctx, token=f"<@{target_id}>") is mentioned_member
    guild.fetch_member.assert_not_awaited()
    guild.query_members.assert_not_awaited()

    # Non-Member (discord.User) in message.mentions falls back to REST guild.fetch_member
    ctx.message.mentions = [MagicMock(spec=discord.User, id=target_id)]
    fetched_member = MagicMock(spec=discord.Member, id=target_id)
    guild.fetch_member = AsyncMock(return_value=fetched_member)
    assert await resolve_guild_member(context=ctx, token=str(target_id)) is fetched_member
    guild.fetch_member.assert_awaited_once_with(target_id)
    guild.query_members.assert_not_awaited()

    # REST fetch_member handles NotFound and HTTPException cleanly
    ctx.message.mentions = []
    guild.fetch_member = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Not found"))
    assert await resolve_guild_member(context=ctx, token=str(departed_id)) is None

    guild.fetch_member = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "Server error"))
    assert await resolve_guild_member(context=ctx, token=str(departed_id)) is None

    # Uncached name lookup returns None immediately without calling query_members
    assert await resolve_guild_member(context=ctx, token="Uncached User") is None
    guild.query_members.assert_not_awaited()


async def test_resolve_guild_member_with_members_intent_uses_converter_and_catches_timeout():
    intents = discord.Intents.default()
    intents.members = True
    guild = _make_member_guild()
    ctx = _make_member_context(guild=guild, intents=intents)

    uncached = MagicMock(spec=discord.Member, id=333000000000000002)
    uncached.name = "jakesmith"
    uncached.global_name = "Jake Smith"
    uncached.nick = "Jake Smith"
    guild.query_members = AsyncMock(return_value=[uncached])

    assert await resolve_guild_member(context=ctx, token="Jake Smith") is uncached
    guild.query_members.assert_awaited_once()

    guild.query_members = AsyncMock(side_effect=TimeoutError("gateway chunk timeout"))
    assert await resolve_guild_member(context=ctx, token="Missing User") is None


async def test_resolve_user_id_paths():
    departed_id = 999888777666555444
    member_id = 333000000000000002
    cached_user_id = 444000000000000003

    cached_member = MagicMock(spec=discord.Member, id=member_id, display_name="Jake")
    guild = _make_member_guild(members=[cached_member])
    ctx = _make_member_context(guild=guild)

    # Blank token exits early
    assert await resolve_user_id(context=ctx, token="   ") is None

    # Mention or raw ID resolves immediately even when not in guild
    assert await resolve_user_id(context=ctx, token=str(departed_id)) == departed_id
    assert await resolve_user_id(context=ctx, token=f"<@!{departed_id}>") == departed_id
    guild.fetch_member.assert_not_awaited()

    # Guild member name resolves via guild member lookup without gateway hang
    assert await resolve_user_id(context=ctx, token="Jake") == member_id
    guild.query_members.assert_not_awaited()

    # Uncached guild name falls back to UserConverter local user cache
    cached_user = MagicMock(spec=discord.User, id=cached_user_id, name="departed_user", global_name="Departed User")
    cached_user.discriminator = "0"
    ctx._state._users = {cached_user_id: cached_user}
    assert await resolve_user_id(context=ctx, token="Departed User") == cached_user_id

    # Also works without a guild context (e.g. DM or detached context)
    dm_ctx = _make_member_context(guild=None)
    dm_ctx._state._users = {cached_user_id: cached_user}
    assert await resolve_user_id(context=dm_ctx, token="Departed User") == cached_user_id

    # Unknown name returns None cleanly
    assert await resolve_user_id(context=ctx, token="unknown_user") is None


async def test_resolve_display_names_cache_hierarchy_fallbacks_and_rate_limit():
    clear_display_name_cache()

    member_cached = MagicMock(spec=discord.Member, id=101, display_name="GuildAlice")
    guild = _make_member_guild(members=[member_cached])

    user_cached = MagicMock(spec=discord.User, id=102, display_name="BotCacheBob")
    fetched_member = MagicMock(spec=discord.Member, id=103, display_name="RestMemberCarol")
    fetched_user = MagicMock(spec=discord.User, id=104, display_name="DepartedDave")

    async def fake_fetch_member(uid: int):
        if uid == 103:
            return fetched_member
        raise discord.NotFound(MagicMock(status=404), "Not found")

    async def fake_fetch_user(uid: int):
        if uid == 104:
            return fetched_user
        raise discord.NotFound(MagicMock(status=404), "Not found")

    guild.fetch_member = AsyncMock(side_effect=fake_fetch_member)
    bot = _make_bot(guild=guild)
    bot.get_user = MagicMock(side_effect=lambda uid: user_cached if uid == 102 else None)
    bot.fetch_user = AsyncMock(side_effect=fake_fetch_user)

    # Local resolution separates cached vs uncached cleanly
    local_map, uncached = resolve_cached_display_names(
        guild=guild,
        bot=bot,
        user_ids=["100", "101", "102", "103", "104", "105", "not-a-digit", "101"],
        existing={"100": "ExistingZero"},
    )
    assert local_map == {
        "100": "ExistingZero",
        "101": "GuildAlice",
        "102": "BotCacheBob",
        "not-a-digit": "User not-a-digit",
    }
    assert uncached == ["103", "104", "105"]
    guild.fetch_member.assert_not_awaited()
    bot.fetch_user.assert_not_awaited()

    # Full resolution fetches uncached IDs, falls back across fetch_member -> fetch_user -> User {id}, and caches
    resolved = await resolve_display_names(
        guild=guild,
        bot=bot,
        user_ids=["100", "101", "102", "103", "104", "105"],
        existing={"100": "ExistingZero"},
    )
    assert resolved == {
        "100": "ExistingZero",
        "101": "GuildAlice",
        "102": "BotCacheBob",
        "103": "RestMemberCarol",
        "104": "DepartedDave",
        "105": "User 105",
    }
    assert guild.fetch_member.await_count == 3
    assert bot.fetch_user.await_count == 2

    # Subsequent call hits TTL cache for REST-fetched IDs without calling REST again
    await resolve_display_names(guild=guild, bot=bot, user_ids=["103", "104", "105"])
    assert guild.fetch_member.await_count == 3
    assert bot.fetch_user.await_count == 2

    # Transient HTTPException is left uncached so a retry succeeds; 429 aborts remaining batch fetches
    clear_display_name_cache()
    err_guild = _make_member_guild()
    err_bot = _make_bot(guild=err_guild)
    err_guild.fetch_member = AsyncMock(
        side_effect=[
            discord.HTTPException(MagicMock(status=500, reason="Error"), {"code": 0, "message": "Err"}),
            MagicMock(spec=discord.Member, id=201, display_name="RecoveredEve"),
        ]
    )
    first_try = await resolve_display_names(guild=err_guild, bot=err_bot, user_ids=["201"])
    second_try = await resolve_display_names(guild=err_guild, bot=err_bot, user_ids=["201"])
    assert first_try == {"201": "User 201"}
    assert second_try == {"201": "RecoveredEve"}

    rate_guild = _make_member_guild()
    rate_bot = _make_bot(guild=rate_guild)
    rate_guild.fetch_member = AsyncMock(
        side_effect=discord.HTTPException(
            MagicMock(status=429, reason="Too Many Requests"),
            {"code": 0, "message": "429"},
        )
    )
    rate_limited = await resolve_display_names(
        guild=rate_guild,
        bot=rate_bot,
        user_ids=[str(300 + idx) for idx in range(10)],
    )
    assert all(rate_limited[str(300 + idx)] == f"User {300 + idx}" for idx in range(10))
    assert rate_guild.fetch_member.await_count <= 5

    # Missing guild and bot falls back cleanly without raising
    assert await resolve_display_names(guild=None, bot=None, user_ids=["999"]) == {"999": "User 999"}
