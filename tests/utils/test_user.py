import asyncio
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ext import commands

from utils.user import (
    DISPLAY_NAME_FETCH_CONCURRENCY,
    ExtractedUserMentions,
    UserMentionParseError,
    clear_display_name_cache,
    clear_guild_member_cache,
    clear_user_bot_cache,
    extract_user_id,
    extract_user_mentions,
    is_bot_or_system_user,
    is_bot_or_unresolvable,
    resolve_cached_display_names,
    resolve_display_names,
    resolve_guild_member,
    resolve_guild_member_by_id,
    resolve_guild_member_display_names,
    resolve_reaction_author_id,
    resolve_user_id,
)


@pytest.fixture(autouse=True)
def _reset_user_caches() -> Iterator[None]:
    clear_user_bot_cache()
    clear_display_name_cache()
    clear_guild_member_cache()
    yield
    clear_user_bot_cache()
    clear_display_name_cache()
    clear_guild_member_cache()


def _make_http_exception(*, status: int) -> discord.HTTPException:
    response = SimpleNamespace(status=status, reason="err")
    return discord.HTTPException(response=response, message=f"http {status}")  # type: ignore[arg-type]


def _make_not_found() -> discord.NotFound:
    response = SimpleNamespace(status=404, reason="Not Found")
    return discord.NotFound(response=response, message="not found")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("123456789012345", 123456789012345),
        ("  1234567890123456789012  ", 1234567890123456789012),
        ("<@12345678901234567>", 12345678901234567),
        ("<@!98765432109876543>", 98765432109876543),
        ("12345678901234", None),
        ("12345678901234567890123", None),
        ("<@&12345678901234567>", None),
        ("<#12345678901234567>", None),
        ("alice", None),
        ("", None),
    ],
)
def test_extract_user_id(token: str, expected: int | None) -> None:
    assert extract_user_id(token=token) == expected


def test_extract_user_mentions_strict_and_trailing_modes() -> None:
    u1 = 100000000000000001
    u2 = 200000000000000002
    u3 = 300000000000000003
    role_id = 400000000000000001

    with pytest.raises(ValueError, match="max_targets must be positive"):
        extract_user_mentions(text=f"<@{u1}>", max_targets=0)

    # Strict multi-target mode deduplicates while preserving order.
    assert extract_user_mentions(
        text=f"  <@{u2}>, <@!{u1}> <@{u2}><@{u3}>  ",
        max_targets=3,
        allow_trailing=False,
    ) == ExtractedUserMentions(user_ids=(u2, u1, u3))

    for bad_strict, expected_reason in (
        (None, "missing"),
        ("   ", "missing"),
        ("alice", "missing"),
        (f", <@{u1}>", "missing"),
        (f"<@&{role_id}>", "role"),
        (f"<@{u1}> <@&{role_id}>", "role"),
        ("@everyone", "mass_mention"),
        (f"<@{u1}>, @here", "mass_mention"),
        (f"<@{u1}>,", "invalid_trailing"),
        (f"<@{u1}>, <@{u2}>,", "invalid_trailing"),
        (f"<@{u1}>,, <@{u2}>", "invalid_trailing"),
        (f"<@{u1}> extra", "invalid_trailing"),
    ):
        with pytest.raises(UserMentionParseError) as exc_info:
            extract_user_mentions(text=bad_strict, max_targets=5, allow_trailing=False)
        assert exc_info.value.reason == expected_reason

    with pytest.raises(UserMentionParseError) as too_many_exc:
        extract_user_mentions(text=f"<@{u1}> <@{u2}> <@{u3}>", max_targets=2, allow_trailing=False)
    assert too_many_exc.value.reason == "too_many"
    assert too_many_exc.value.max_targets == 2

    # max_targets=1 rejects duplicates and multiple mentions with reason="multiple".
    assert extract_user_mentions(text=f" <@!{u1}> ", max_targets=1, allow_trailing=False) == ExtractedUserMentions(
        user_ids=(u1,)
    )
    for multiple_input in (f"<@{u1}> <@{u2}>", f"<@{u1}>, <@{u1}>"):
        with pytest.raises(UserMentionParseError) as mult_exc:
            extract_user_mentions(text=multiple_input, max_targets=1, allow_trailing=False)
        assert mult_exc.value.reason == "multiple"

    # Leading-mention mode preserves trailing text and consumes separator before trailing text.
    assert extract_user_mentions(
        text=f"  <@{u1}>, <@{u2}>, thanks for carrying!",
        max_targets=5,
        allow_trailing=True,
    ) == ExtractedUserMentions(user_ids=(u1, u2), trailing_text="thanks for carrying!")
    assert extract_user_mentions(
        text=f"<@{u1}>,<@{u2}>,",
        max_targets=5,
        allow_trailing=True,
    ) == ExtractedUserMentions(user_ids=(u1, u2), trailing_text="")
    assert extract_user_mentions(
        text=f"<@{u1}> @everyone_squad gg",
        max_targets=5,
        allow_trailing=True,
    ) == ExtractedUserMentions(user_ids=(u1,), trailing_text="@everyone_squad gg")


async def test_resolve_guild_member_uses_cache_fetch_and_member_converter(monkeypatch: pytest.MonkeyPatch) -> None:
    cached_member = MagicMock(spec=discord.Member)
    cached_member.id = 12345678901234567
    fetched_member = MagicMock(spec=discord.Member)
    fetched_member.id = 22345678901234567

    guild = MagicMock()
    guild.get_member.side_effect = lambda uid: cached_member if uid == 12345678901234567 else None
    guild.fetch_member = AsyncMock(
        side_effect=lambda uid: fetched_member if uid == 22345678901234567 else (_ for _ in ()).throw(_make_not_found())
    )
    bot = SimpleNamespace(intents=SimpleNamespace(members=True))
    context = SimpleNamespace(guild=guild, bot=bot, message=None)

    assert await resolve_guild_member(context=context, token="<@12345678901234567>") is cached_member  # type: ignore[arg-type]
    assert await resolve_guild_member(context=context, token="22345678901234567") is fetched_member  # type: ignore[arg-type]
    assert await resolve_guild_member(context=context, token="32345678901234567") is None  # type: ignore[arg-type]

    converted_member = SimpleNamespace(id=55555555555555555)
    convert_mock = AsyncMock(return_value=converted_member)
    monkeypatch.setattr(commands.MemberConverter, "convert", convert_mock)

    assert await resolve_guild_member(context=context, token="alice") is converted_member  # type: ignore[arg-type]
    convert_mock.assert_awaited_once_with(context, "alice")


async def test_resolve_guild_member_skips_converter_without_members_intent_and_handles_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guild = MagicMock()
    guild.get_member.return_value = None
    convert_mock = AsyncMock(side_effect=commands.BadArgument("missing"))
    monkeypatch.setattr(commands.MemberConverter, "convert", convert_mock)

    no_intent_ctx = SimpleNamespace(guild=guild, bot=SimpleNamespace(intents=SimpleNamespace(members=False)))
    assert await resolve_guild_member(context=no_intent_ctx, token="alice") is None  # type: ignore[arg-type]
    convert_mock.assert_not_awaited()

    with_intent_ctx = SimpleNamespace(guild=guild, bot=SimpleNamespace(intents=SimpleNamespace(members=True)))
    assert await resolve_guild_member(context=with_intent_ctx, token="alice") is None  # type: ignore[arg-type]

    monkeypatch.setattr(commands.MemberConverter, "convert", AsyncMock(side_effect=TimeoutError()))
    assert await resolve_guild_member(context=with_intent_ctx, token="alice") is None  # type: ignore[arg-type]

    no_guild_ctx = SimpleNamespace(guild=None, bot=SimpleNamespace(intents=SimpleNamespace(members=True)))
    assert await resolve_guild_member(context=no_guild_ctx, token="alice") is None  # type: ignore[arg-type]


async def test_resolve_guild_member_by_id_checks_author_cache_mentions_and_fetch() -> None:
    actor = MagicMock(spec=discord.Member)
    actor.id = 11111111111111111
    cached_member = MagicMock(spec=discord.Member)
    cached_member.id = 22222222222222222
    mentioned_member = MagicMock(spec=discord.Member)
    mentioned_member.id = 33333333333333333
    fetched_member = MagicMock(spec=discord.Member)
    fetched_member.id = 44444444444444444

    guild = MagicMock()
    guild.id = 999
    guild.get_member.side_effect = lambda uid: cached_member if uid == cached_member.id else None

    async def _fetch_member(uid: int) -> MagicMock:
        if uid == fetched_member.id:
            return fetched_member
        if uid == 55555555555555555:
            raise _make_http_exception(status=500)
        raise _make_not_found()

    guild.fetch_member = AsyncMock(side_effect=_fetch_member)
    message = SimpleNamespace(mentions=[mentioned_member])
    context = SimpleNamespace(guild=guild, author=actor, message=message)

    assert await resolve_guild_member_by_id(context=context, user_id=actor.id) is actor  # type: ignore[arg-type]
    assert await resolve_guild_member(context=context, token=f"<@{actor.id}>") is actor  # type: ignore[arg-type]
    guild.get_member.assert_not_called()
    guild.fetch_member.assert_not_awaited()

    assert await resolve_guild_member_by_id(context=context, user_id=cached_member.id) is cached_member  # type: ignore[arg-type]
    assert await resolve_guild_member_by_id(context=context, user_id=mentioned_member.id) is mentioned_member  # type: ignore[arg-type]
    guild.fetch_member.assert_not_awaited()

    assert await resolve_guild_member_by_id(context=context, user_id=fetched_member.id) is fetched_member  # type: ignore[arg-type]
    assert await resolve_guild_member_by_id(context=context, user_id=66666666666666666) is None  # type: ignore[arg-type]
    assert await resolve_guild_member_by_id(context=context, user_id=55555555555555555) is None  # type: ignore[arg-type]

    no_guild_ctx = SimpleNamespace(guild=None, author=actor, message=None)
    assert await resolve_guild_member_by_id(context=no_guild_ctx, user_id=actor.id) is None  # type: ignore[arg-type]


async def test_resolve_user_id_prefers_extracted_id_else_member_or_user_converter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    no_guild_ctx = SimpleNamespace(guild=None, bot=None)
    assert await resolve_user_id(context=no_guild_ctx, token="<@!12345678901234567>") == 12345678901234567  # type: ignore[arg-type]

    guild_ctx = SimpleNamespace(guild=MagicMock(), bot=SimpleNamespace(intents=SimpleNamespace(members=True)))
    member_convert = AsyncMock(return_value=SimpleNamespace(id=77777777777777777))
    user_convert = AsyncMock(return_value=SimpleNamespace(id=88888888888888888))
    monkeypatch.setattr(commands.MemberConverter, "convert", member_convert)
    monkeypatch.setattr(commands.UserConverter, "convert", user_convert)

    assert await resolve_user_id(context=guild_ctx, token="alice") == 77777777777777777  # type: ignore[arg-type]
    member_convert.assert_awaited_once_with(guild_ctx, "alice")
    user_convert.assert_not_awaited()

    monkeypatch.setattr(commands.MemberConverter, "convert", AsyncMock(side_effect=commands.BadArgument("missing")))
    assert await resolve_user_id(context=guild_ctx, token="bob#1234") == 88888888888888888  # type: ignore[arg-type]
    user_convert.assert_awaited_once_with(guild_ctx, "bob#1234")

    monkeypatch.setattr(commands.UserConverter, "convert", AsyncMock(side_effect=commands.BadArgument("not found")))
    assert await resolve_user_id(context=no_guild_ctx, token="unknown") is None  # type: ignore[arg-type]


def test_is_bot_or_system_user() -> None:
    assert is_bot_or_system_user(SimpleNamespace(bot=True, system=False)) is True
    assert is_bot_or_system_user(SimpleNamespace(bot=False, system=True)) is True
    assert is_bot_or_system_user(SimpleNamespace(bot=False, system=False)) is False
    assert is_bot_or_system_user(SimpleNamespace()) is False


def test_resolve_cached_display_names_uses_existing_guild_bot_and_returns_missing() -> None:
    guild = MagicMock()
    guild.id = 1
    guild.get_member.side_effect = lambda uid: SimpleNamespace(display_name="GuildAlice") if uid == 100 else None
    bot = MagicMock()
    bot.get_user.side_effect = lambda uid: SimpleNamespace(display_name="GlobalBob") if uid == 200 else None

    resolved, missing = resolve_cached_display_names(
        guild=guild,
        bot=bot,
        user_ids=["100", "200", "300", "100", "400", "400", "bad", "-5"],
        existing={"300": "ExistingCarol"},
    )

    assert resolved == {
        "100": "GuildAlice",
        "200": "GlobalBob",
        "300": "ExistingCarol",
        "bad": "User bad",
        "-5": "User -5",
    }
    assert missing == ["400"]


async def test_resolve_display_names_caches_fetches_and_clears_on_request() -> None:
    guild = MagicMock()
    guild.id = 2
    guild.get_member.return_value = None
    guild.fetch_member = AsyncMock(return_value=SimpleNamespace(display_name="FetchedName"))
    bot = MagicMock()
    bot.get_user.return_value = None

    assert await resolve_display_names(guild=guild, bot=bot, user_ids=["901"]) == {"901": "FetchedName"}
    assert await resolve_display_names(guild=guild, bot=bot, user_ids=["901"]) == {"901": "FetchedName"}
    guild.fetch_member.assert_awaited_once_with(901)

    clear_display_name_cache()
    assert await resolve_display_names(guild=guild, bot=bot, user_ids=["901"]) == {"901": "FetchedName"}
    assert guild.fetch_member.await_count == 2


async def test_resolve_display_names_fetches_member_and_user_fallbacks() -> None:
    guild = MagicMock()
    guild.id = 10
    guild.get_member.return_value = None

    async def fetch_member(uid: int) -> SimpleNamespace:
        if uid == 1:
            return SimpleNamespace(display_name="MemberOne")
        if uid == 2:
            return SimpleNamespace(display_name="   ")
        if uid == 3:
            raise _make_not_found()
        raise AssertionError(f"unexpected uid={uid}")

    async def fetch_user(uid: int) -> SimpleNamespace:
        if uid == 2:
            return SimpleNamespace(display_name="UserTwo")
        if uid == 3:
            raise _make_not_found()
        raise AssertionError(f"unexpected uid={uid}")

    guild.fetch_member = AsyncMock(side_effect=fetch_member)
    bot = MagicMock()
    bot.get_user.return_value = None
    bot.fetch_user = AsyncMock(side_effect=fetch_user)

    result = await resolve_display_names(
        guild=guild,
        bot=bot,
        user_ids=["1", "2", "3"],
    )

    assert result == {
        "1": "MemberOne",
        "2": "UserTwo",
        "3": "User 3",
    }


async def test_resolve_display_names_stops_queued_fetches_after_rate_limit() -> None:
    guild = MagicMock()
    guild.id = 12
    guild.get_member.return_value = None
    rate_limit_triggered = asyncio.Event()
    total_users = DISPLAY_NAME_FETCH_CONCURRENCY + 2

    async def fetch_member(uid: int) -> SimpleNamespace:
        if uid == 1:
            rate_limit_triggered.set()
            raise _make_http_exception(status=429)
        if uid <= DISPLAY_NAME_FETCH_CONCURRENCY:
            await rate_limit_triggered.wait()
            await asyncio.sleep(0.02)
            return SimpleNamespace(display_name=f"Member{uid}")
        raise AssertionError(f"unexpected fetch_member({uid}) after rate limit")

    guild.fetch_member = AsyncMock(side_effect=fetch_member)
    bot = MagicMock()
    bot.get_user.return_value = None

    user_ids = [str(i) for i in range(1, total_users + 1)]
    result = await resolve_display_names(guild=guild, bot=bot, user_ids=user_ids)

    assert result["1"] == "User 1"
    for uid in range(2, DISPLAY_NAME_FETCH_CONCURRENCY + 1):
        assert result[str(uid)] == f"Member{uid}"
    for uid in range(DISPLAY_NAME_FETCH_CONCURRENCY + 1, total_users + 1):
        assert result[str(uid)] == f"User {uid}"


async def test_resolve_display_names_caps_fetch_concurrency() -> None:
    guild = MagicMock()
    guild.id = 11
    guild.get_member.return_value = None
    active = 0
    max_active = 0

    async def fetch_member(uid: int) -> SimpleNamespace:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.01)
        active -= 1
        return SimpleNamespace(display_name=f"Name{uid}")

    guild.fetch_member = AsyncMock(side_effect=fetch_member)
    bot = MagicMock()
    bot.get_user.return_value = None

    user_ids = [str(i) for i in range(1, DISPLAY_NAME_FETCH_CONCURRENCY * 3 + 1)]
    resolved = await resolve_display_names(guild=guild, bot=bot, user_ids=user_ids)

    assert len(resolved) == len(user_ids)
    assert max_active <= DISPLAY_NAME_FETCH_CONCURRENCY
    assert max_active > 1


async def test_is_bot_or_unresolvable_checks_caches_and_rest_fallbacks() -> None:
    bot = MagicMock()
    bot.get_user.return_value = None
    guild = MagicMock()
    guild.get_member.side_effect = lambda uid: SimpleNamespace(bot=True, system=False) if uid == 10 else None
    assert await is_bot_or_unresolvable(bot=bot, user_id=10, guild=guild) is True

    guild.get_member.side_effect = None
    guild.get_member.return_value = None
    guild.fetch_member = AsyncMock(side_effect=_make_not_found())
    bot.fetch_user = AsyncMock(return_value=SimpleNamespace(bot=False, system=False))

    assert await is_bot_or_unresolvable(bot=bot, user_id=20, guild=guild) is False
    assert await is_bot_or_unresolvable(bot=bot, user_id=20, guild=guild) is False
    bot.fetch_user.assert_awaited_once_with(20)

    bot.fetch_user = AsyncMock(side_effect=_make_not_found())
    assert await is_bot_or_unresolvable(bot=bot, user_id=30, guild=None) is True

    bot.fetch_user = AsyncMock(side_effect=_make_http_exception(status=500))
    assert await is_bot_or_unresolvable(bot=bot, user_id=40, guild=None) is True
    assert await is_bot_or_unresolvable(bot=bot, user_id=0, guild=None) is True


async def test_resolve_reaction_author_id_checks_cache_eligibility_payload_and_channel_fetch() -> None:
    human_msg = SimpleNamespace(id=500, webhook_id=None, author=SimpleNamespace(id=99, bot=False, system=False))
    bot_msg = SimpleNamespace(id=501, webhook_id=None, author=SimpleNamespace(id=77, bot=True, system=False))
    webhook_msg = SimpleNamespace(id=502, webhook_id=123, author=SimpleNamespace(id=66, bot=False, system=False))
    bot = MagicMock()
    bot.cached_messages = [bot_msg, webhook_msg, human_msg]

    assert (
        await resolve_reaction_author_id(
            bot=bot,
            payload=SimpleNamespace(message_id=500, channel_id=700, user_id=50, guild_id=None, message_author_id=None),  # type: ignore[arg-type]
        )
        == 99
    )
    assert (
        await resolve_reaction_author_id(
            bot=bot,
            payload=SimpleNamespace(message_id=500, channel_id=700, user_id=99, guild_id=None, message_author_id=None),  # type: ignore[arg-type]
        )
        is None
    )
    assert (
        await resolve_reaction_author_id(
            bot=bot,
            payload=SimpleNamespace(message_id=501, channel_id=700, user_id=50, guild_id=None, message_author_id=None),  # type: ignore[arg-type]
        )
        is None
    )
    assert (
        await resolve_reaction_author_id(
            bot=bot,
            payload=SimpleNamespace(message_id=502, channel_id=700, user_id=50, guild_id=None, message_author_id=None),  # type: ignore[arg-type]
        )
        is None
    )

    bot.cached_messages = MagicMock()
    bot.get_user.return_value = None
    bot.fetch_user = AsyncMock(return_value=SimpleNamespace(bot=False, system=False))
    guild_from_bot = MagicMock()
    guild_from_bot.get_member.return_value = None
    guild_from_bot.fetch_member = AsyncMock(side_effect=_make_not_found())
    bot.get_guild.return_value = guild_from_bot

    payload_with_author = SimpleNamespace(
        message_id=503,
        channel_id=700,
        user_id=50,
        guild_id=1,
        message_author_id=88,
    )
    assert await resolve_reaction_author_id(bot=bot, payload=payload_with_author) == 88  # type: ignore[arg-type]

    channel = MagicMock()
    channel.fetch_message = AsyncMock(
        return_value=SimpleNamespace(webhook_id=None, author=SimpleNamespace(id=77, bot=False, system=False))
    )
    bot.get_channel.return_value = None
    bot.get_partial_messageable.return_value = channel
    payload_fetch = SimpleNamespace(
        message_id=504,
        channel_id=700,
        user_id=50,
        guild_id=1,
        message_author_id=None,
    )

    assert await resolve_reaction_author_id(bot=bot, payload=payload_fetch, guild=SimpleNamespace(id=1)) == 77  # type: ignore[arg-type]
    bot.get_partial_messageable.assert_called_once_with(700, guild_id=1)

    channel.fetch_message = AsyncMock(side_effect=_make_not_found())
    assert await resolve_reaction_author_id(bot=bot, payload=payload_fetch) is None  # type: ignore[arg-type]


async def test_resolve_guild_member_display_names_short_circuits_fast_paths_and_chunked() -> None:
    assert await resolve_guild_member_display_names(guild=None, user_ids=[100]) == {}

    guild = MagicMock(spec=discord.Guild)
    guild.id = 1
    guild.chunked = False
    guild.get_member.return_value = None
    guild.fetch_member = AsyncMock()

    assert await resolve_guild_member_display_names(guild=guild, user_ids=[]) == {}
    assert (
        await resolve_guild_member_display_names(
            guild=guild,
            user_ids=[True, False, 0, -5, "100"],  # type: ignore[list-item]
        )
        == {}
    )
    guild.get_member.assert_not_called()
    guild.fetch_member.assert_not_awaited()

    known_human = SimpleNamespace(display_name="KnownAlice", bot=False, system=False)
    known_blank = SimpleNamespace(display_name="   ", bot=False, system=False)
    known_bot = SimpleNamespace(display_name="KnownBot", bot=True, system=False)
    known_sys = SimpleNamespace(display_name="KnownSys", bot=False, system=True)
    cached_human = SimpleNamespace(display_name="CachedBob", bot=False, system=False)
    cached_bot = SimpleNamespace(display_name="CachedBot", bot=True, system=False)

    guild.get_member.side_effect = lambda uid: {
        200: cached_human,
        201: cached_bot,
    }.get(uid)

    resolved = await resolve_guild_member_display_names(
        guild=guild,
        user_ids=[100, 101, 102, 103, 200, 201, 100, 200],
        known_members={
            100: known_human,  # type: ignore[dict-item]
            101: known_blank,  # type: ignore[dict-item]
            102: known_bot,  # type: ignore[dict-item]
            103: known_sys,  # type: ignore[dict-item]
        },
    )
    assert resolved == {
        100: "KnownAlice",
        101: "User 101",
        200: "CachedBob",
    }
    guild.fetch_member.assert_not_awaited()
    # known_members skipped guild.get_member entirely
    assert [call.args[0] for call in guild.get_member.call_args_list] == [200, 201]

    # When guild.chunked is True, uncached IDs are treated as non-members without REST calls
    guild.chunked = True
    guild.get_member.side_effect = lambda uid: cached_human if uid == 200 else None
    assert await resolve_guild_member_display_names(guild=guild, user_ids=[200, 300]) == {200: "CachedBob"}
    guild.fetch_member.assert_not_awaited()


async def test_resolve_guild_member_display_names_rest_caching_and_errors() -> None:
    guild = MagicMock(spec=discord.Guild)
    guild.id = 2
    guild.chunked = False
    guild.get_member.return_value = None

    async def fetch_member(uid: int) -> SimpleNamespace:
        if uid == 10:
            return SimpleNamespace(display_name="RestAlice", bot=False, system=False)
        if uid == 11:
            return SimpleNamespace(display_name="Bot11", bot=True, system=False)
        if uid == 12:
            raise _make_not_found()
        raise AssertionError(f"unexpected uid={uid}")

    guild.fetch_member = AsyncMock(side_effect=fetch_member)

    first = await resolve_guild_member_display_names(guild=guild, user_ids=[10, 11, 12])
    second = await resolve_guild_member_display_names(guild=guild, user_ids=[10, 11, 12])
    assert first == {10: "RestAlice"}
    assert second == {10: "RestAlice"}
    assert guild.fetch_member.await_count == 3

    clear_guild_member_cache()
    await resolve_guild_member_display_names(guild=guild, user_ids=[10])
    assert guild.fetch_member.await_count == 4

    # Transient 500 fails closed AND stays uncached so subsequent retry succeeds
    clear_guild_member_cache()
    guild.fetch_member = AsyncMock(
        side_effect=[
            _make_http_exception(status=500),
            SimpleNamespace(display_name="RecoveredUser", bot=False, system=False),
        ]
    )
    assert await resolve_guild_member_display_names(guild=guild, user_ids=[20]) == {}
    assert await resolve_guild_member_display_names(guild=guild, user_ids=[20]) == {20: "RecoveredUser"}
    assert guild.fetch_member.await_count == 2

    # 429 rate limit fails closed and halts remaining queued fetches
    clear_guild_member_cache()
    rate_limit_triggered = asyncio.Event()
    total_users = DISPLAY_NAME_FETCH_CONCURRENCY + 2

    async def fetch_rate_limited(uid: int) -> SimpleNamespace:
        if uid == 1:
            rate_limit_triggered.set()
            raise _make_http_exception(status=429)
        if uid <= DISPLAY_NAME_FETCH_CONCURRENCY:
            await rate_limit_triggered.wait()
            await asyncio.sleep(0.02)
            return SimpleNamespace(display_name=f"Member{uid}", bot=False, system=False)
        raise AssertionError(f"unexpected fetch_member({uid}) after rate limit")

    guild.fetch_member = AsyncMock(side_effect=fetch_rate_limited)
    res_429 = await resolve_guild_member_display_names(guild=guild, user_ids=list(range(1, total_users + 1)))
    assert 1 not in res_429
    for uid in range(2, DISPLAY_NAME_FETCH_CONCURRENCY + 1):
        assert res_429[uid] == f"Member{uid}"
    for uid in range(DISPLAY_NAME_FETCH_CONCURRENCY + 1, total_users + 1):
        assert uid not in res_429

    # Concurrency cap <= DISPLAY_NAME_FETCH_CONCURRENCY
    clear_guild_member_cache()
    active = 0
    max_active = 0

    async def fetch_concurrent(uid: int) -> SimpleNamespace:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.01)
        active -= 1
        return SimpleNamespace(display_name=f"Name{uid}", bot=False, system=False)

    guild.fetch_member = AsyncMock(side_effect=fetch_concurrent)
    batch_ids = list(range(1000, 1000 + DISPLAY_NAME_FETCH_CONCURRENCY * 3))
    res_conc = await resolve_guild_member_display_names(guild=guild, user_ids=batch_ids)
    assert len(res_conc) == len(batch_ids)
    assert 1 < max_active <= DISPLAY_NAME_FETCH_CONCURRENCY
