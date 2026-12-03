from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ext import commands

from services import MAX_FAME_TARGETS as PKG_MAX_FAME_TARGETS
from services import (
    BotTargetError,
    FameGuildOnlyError,
    FameMemberNotFoundError,
    InvalidFameMessageError,
    SelfFameError,
)
from services import FameCheckParseResult as PKG_CHECK_RESULT_CLS
from services import FameMentionParseResult as PKG_RESULT_CLS
from services import FameParseError as PKG_PARSE_ERROR
from services import extract_fame_check_target_id as pkg_extract_check
from services import extract_leading_fame_targets as pkg_extract
from services import parse_fame_check_args as pkg_parse_check
from services import parse_fame_mention_args as pkg_parse
from services import resolve_message_mentions as pkg_resolve_mentions
from services.fame.parser import (
    MAX_FAME_TARGETS,
    FameAction,
    FameCheckParseResult,
    FameMentionParseResult,
    FameParseError,
    extract_fame_check_target_id,
    extract_leading_fame_targets,
    parse_fame_check_args,
    parse_fame_mention_args,
    resolve_message_mentions,
)
from utils import MAX_FAME_MESSAGE_LENGTH as PKG_MAX_FAME_MESSAGE_LENGTH
from utils.constants import GUILD_ONLY_ERROR, MAX_FAME_MESSAGE_LENGTH
from views.fame import format_fame_error_message

ACTOR_ID = 100000000000000001
TARGET_1_ID = 200000000000000001
TARGET_2_ID = 200000000000000002
TARGET_3_ID = 200000000000000003
BOT_TARGET_ID = 300000000000000001
SYSTEM_TARGET_ID = 300000000000000002
ROLE_ID = 400000000000000001
CHANNEL_ID = 500000000000000001
OTHER_GUILD_CHANNEL_ID = 500000000000000099
DEPARTED_ID = 900000000000000099


def _make_member(
    *,
    user_id: int,
    display_name: str | None = None,
    bot: bool = False,
    system: bool = False,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = bot
    member.system = system
    member.display_name = display_name or f"User{user_id}"
    member.mention = f"<@{user_id}>"
    return member


def _make_role(*, role_id: int, name: str) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.name = name
    role.mention = f"<@&{role_id}>"
    return role


def _make_channel(*, channel_id: int, name: str) -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.name = name
    channel.mention = f"<#{channel_id}>"
    return channel


def _make_context(
    *,
    actor: MagicMock | None = None,
    guild_members: list[MagicMock] | None = None,
    message_mentions: list[MagicMock] | None = None,
    roles: list[MagicMock] | None = None,
    role_mentions: list[MagicMock] | None = None,
    channels: list[MagicMock] | None = None,
    channel_mentions: list[MagicMock] | None = None,
    cached_users: list[MagicMock] | None = None,
    fetched_members: dict[int, MagicMock] | None = None,
    in_dm: bool = False,
) -> MagicMock:
    resolved_actor = actor if actor is not None else _make_member(user_id=ACTOR_ID, display_name="Alice")
    member_map = {member.id: member for member in (guild_members or [])}
    role_map = {role.id: role for role in (roles or [])}
    channel_map = {channel.id: channel for channel in (channels or [])}
    user_map = {user.id: user for user in (cached_users or [])}
    fetch_map = fetched_members or {}

    bot = MagicMock(spec=commands.Bot)
    bot.intents = discord.Intents.default()
    bot.get_user = MagicMock(side_effect=lambda uid: user_map.get(uid))
    bot.fetch_user = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Not found"))
    bot.get_channel = MagicMock(return_value=_make_channel(channel_id=OTHER_GUILD_CHANNEL_ID, name="secret-other"))

    guild: MagicMock | None = None
    if not in_dm:
        guild = MagicMock(spec=discord.Guild)
        guild.id = 111000000000000001
        guild.get_member = MagicMock(side_effect=lambda uid: member_map.get(uid))
        guild.get_role = MagicMock(side_effect=lambda rid: role_map.get(rid))
        guild.get_channel_or_thread = MagicMock(side_effect=lambda cid: channel_map.get(cid))

        async def _fetch_member(uid: int) -> MagicMock:
            if uid in fetch_map:
                return fetch_map[uid]
            raise discord.NotFound(MagicMock(status=404), "Unknown Member")

        guild.fetch_member = AsyncMock(side_effect=_fetch_member)

    message = MagicMock(spec=discord.Message)
    message.mentions = message_mentions or []
    message.role_mentions = role_mentions or []
    message.channel_mentions = channel_mentions or []

    ctx = MagicMock(spec=commands.Context)
    ctx.bot = bot
    ctx.guild = guild
    ctx.author = resolved_actor
    ctx.message = message
    return ctx


def test_fame_parser_exports_and_constants():
    assert PKG_MAX_FAME_TARGETS == MAX_FAME_TARGETS == 50
    assert PKG_MAX_FAME_MESSAGE_LENGTH == MAX_FAME_MESSAGE_LENGTH == 140
    assert PKG_RESULT_CLS is FameMentionParseResult
    assert PKG_CHECK_RESULT_CLS is FameCheckParseResult
    assert PKG_PARSE_ERROR is FameParseError
    assert issubclass(FameParseError, Exception)
    assert not issubclass(FameParseError, ValueError)
    assert pkg_extract is extract_leading_fame_targets
    assert pkg_extract_check is extract_fame_check_target_id
    assert pkg_parse is parse_fame_mention_args
    assert pkg_parse_check is parse_fame_check_args
    assert pkg_resolve_mentions is resolve_message_mentions


@pytest.mark.parametrize(
    ("args", "expected_ids", "expected_raw_msg"),
    [
        (f"<@{TARGET_1_ID}>", [TARGET_1_ID], ""),
        (f"  <@!{TARGET_1_ID}>  ", [TARGET_1_ID], ""),
        (f"<@{TARGET_1_ID}> <@{TARGET_2_ID}>", [TARGET_1_ID, TARGET_2_ID], ""),
        (f"<@{TARGET_1_ID}><@{TARGET_2_ID}><@!{TARGET_3_ID}>", [TARGET_1_ID, TARGET_2_ID, TARGET_3_ID], ""),
        (f"<@{TARGET_1_ID}>, <@{TARGET_2_ID}>, <@{TARGET_3_ID}>", [TARGET_1_ID, TARGET_2_ID, TARGET_3_ID], ""),
        (f"<@{TARGET_1_ID}>,<@{TARGET_2_ID}>,", [TARGET_1_ID, TARGET_2_ID], ""),
        (f"<@{TARGET_1_ID}>\n<@{TARGET_2_ID}>\ngreat raid", [TARGET_1_ID, TARGET_2_ID], "great raid"),
        (f"<@{TARGET_1_ID}>, thanks for carrying!", [TARGET_1_ID], "thanks for carrying!"),
        (f"<@{TARGET_1_ID}><@{TARGET_2_ID}>helping learn a boss", [TARGET_1_ID, TARGET_2_ID], "helping learn a boss"),
        (
            f"<@{TARGET_2_ID}> <@{TARGET_1_ID}> <@!{TARGET_2_ID}> <@{TARGET_3_ID}> gg",
            [TARGET_2_ID, TARGET_1_ID, TARGET_3_ID],
            "gg",
        ),
        (f"<@{TARGET_1_ID}> 100 iq play", [TARGET_1_ID], "100 iq play"),
        (f"<@{TARGET_1_ID}> {TARGET_2_ID}", [TARGET_1_ID], str(TARGET_2_ID)),
        (f"<@{TARGET_1_ID}> thanks <@{TARGET_2_ID}>", [TARGET_1_ID], f"thanks <@{TARGET_2_ID}>"),
        (f"<@{TARGET_1_ID}> thanks <@&{ROLE_ID}> and @everyone", [TARGET_1_ID], f"thanks <@&{ROLE_ID}> and @everyone"),
    ],
)
def test_extract_leading_fame_targets_valid_formats(args: str, expected_ids: list[int], expected_raw_msg: str):
    target_ids, raw_message = extract_leading_fame_targets(args=args, action="raise")
    assert target_ids == expected_ids
    assert raw_message == expected_raw_msg


@pytest.mark.parametrize("action", ["raise", "drop"])
@pytest.mark.parametrize(
    ("args", "expected_reason", "expected_fragment"),
    [
        (None, "missing_targets", "Please mention at least one user"),
        ("", "missing_targets", "Please mention at least one user"),
        ("   \n\t ", "missing_targets", "Please mention at least one user"),
        ("Jake", "missing_targets", "Please mention at least one user"),
        (str(TARGET_1_ID), "missing_targets", "Please mention at least one user"),
        (f"<#{CHANNEL_ID}>", "missing_targets", "Please mention at least one user"),
        (f", <@{TARGET_1_ID}>", "missing_targets", "Please mention at least one user"),
        ("<@12345>", "missing_targets", "Please mention at least one user"),
        (f"<@&{ROLE_ID}>", "role_target", "for a role"),
        (f"<@{TARGET_1_ID}> <@&{ROLE_ID}>", "role_target", "for a role"),
        (f"<@{TARGET_1_ID}>, <@&{ROLE_ID}> great carry", "role_target", "for a role"),
        ("@everyone", "mass_mention_target", "`@everyone` or `@here`"),
        ("@here", "mass_mention_target", "`@everyone` or `@here`"),
        (f"<@{TARGET_1_ID}> @everyone", "mass_mention_target", "`@everyone` or `@here`"),
        (f"<@{TARGET_1_ID}>, @here thanks", "mass_mention_target", "`@everyone` or `@here`"),
        (f"<@{TARGET_1_ID}> @Everyone", "mass_mention_target", "`@everyone` or `@here`"),
    ],
)
def test_extract_leading_fame_targets_rejects_invalid_targets(
    action: FameAction,
    args: str | None,
    expected_reason: str,
    expected_fragment: str,
):
    with pytest.raises(FameParseError) as exc_info:
        extract_leading_fame_targets(args=args, action=action)
    assert exc_info.value.reason == expected_reason
    assert exc_info.value.action == action
    error = format_fame_error_message(error=exc_info.value)
    assert expected_fragment in error
    if expected_reason in {"role_target", "mass_mention_target"}:
        assert f"cannot {action} fame" in error


def test_extract_leading_fame_targets_allows_words_starting_with_everyone_or_here_after_target():
    target_ids, raw_message = extract_leading_fame_targets(
        args=f"<@{TARGET_1_ID}> @everyone_squad gg",
        action="raise",
    )
    assert target_ids == [TARGET_1_ID]
    assert raw_message == "@everyone_squad gg"


def test_extract_leading_fame_targets_rejects_unsupported_action():
    with pytest.raises(ValueError, match="Unsupported fame action"):
        extract_leading_fame_targets(args=f"<@{TARGET_1_ID}>", action="set")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="Unsupported fame action"):
        extract_leading_fame_targets(args="", action="unknown")  # type: ignore[arg-type]


async def test_parse_fame_mention_args_rejects_unsupported_action_and_dm():
    ctx_dm = _make_context(in_dm=True)
    res_dm = await parse_fame_mention_args(context=ctx_dm, args=f"<@{TARGET_1_ID}>", action="raise")
    assert not res_dm.success
    assert isinstance(res_dm.error, FameGuildOnlyError)
    assert format_fame_error_message(error=res_dm.error) == GUILD_ONLY_ERROR

    with pytest.raises(ValueError, match="Unsupported fame action"):
        await parse_fame_mention_args(context=ctx_dm, args=f"<@{TARGET_1_ID}>", action="check")  # type: ignore[arg-type]


async def test_parse_fame_mention_args_single_and_multi_targets_from_message_mentions_without_rest():
    m1 = _make_member(user_id=TARGET_1_ID, display_name="Bob")
    m2 = _make_member(user_id=TARGET_2_ID, display_name="Carol")
    m3 = _make_member(user_id=TARGET_3_ID, display_name="Dave")
    ctx = _make_context(message_mentions=[m1, m2, m3])

    res = await parse_fame_mention_args(
        context=ctx,
        args=f"<@{TARGET_2_ID}>, <@{TARGET_1_ID}>, <@{TARGET_2_ID}>, <@!{TARGET_3_ID}> helping learn a boss",
        action="raise",
    )

    assert res.success is True
    assert res.error is None
    assert res.targets == (m2, m1, m3)
    assert res.all_targets == (m2, m1, m3)
    assert res.include_actor is False
    assert res.message == "helping learn a boss"
    ctx.guild.fetch_member.assert_not_awaited()


async def test_parse_fame_mention_args_50_target_cap_and_51_rejection():
    base_id = 700000000000000000
    members_50 = [_make_member(user_id=base_id + idx, display_name=f"Player{idx}") for idx in range(50)]
    ctx = _make_context(message_mentions=members_50)

    mentions_50 = " ".join(f"<@{m.id}>" for m in members_50)
    # Include a duplicate mention to verify cap is enforced after deduplication
    res_50 = await parse_fame_mention_args(
        context=ctx,
        args=f"{mentions_50} <@{members_50[0].id}> full raid!",
        action="raise",
    )
    assert res_50.success is True
    assert len(res_50.targets) == 50
    assert res_50.message == "full raid!"
    ctx.guild.fetch_member.assert_not_awaited()

    extra_51 = base_id + 50
    res_51_raise = await parse_fame_mention_args(
        context=ctx,
        args=f"{mentions_50} <@{extra_51}>",
        action="raise",
    )
    assert not res_51_raise.success
    assert res_51_raise.targets == ()
    assert isinstance(res_51_raise.error, FameParseError)
    assert res_51_raise.error.reason == "too_many_targets"
    assert format_fame_error_message(error=res_51_raise.error) == "You can only raise fame for up to 50 users at once."

    res_51_drop = await parse_fame_mention_args(
        context=ctx,
        args=f"{mentions_50} <@{extra_51}>",
        action="drop",
    )
    assert not res_51_drop.success
    assert isinstance(res_51_drop.error, FameParseError)
    assert res_51_drop.error.reason == "too_many_targets"
    assert format_fame_error_message(error=res_51_drop.error) == "You can only drop fame for up to 50 users at once."


async def test_parse_fame_mention_args_actor_self_inclusion_fame_vs_defame():
    actor = _make_member(user_id=ACTOR_ID, display_name="Alice")
    bob = _make_member(user_id=TARGET_1_ID, display_name="Bob")
    carol = _make_member(user_id=TARGET_2_ID, display_name="Carol")
    ctx = _make_context(actor=actor, message_mentions=[bob, carol])

    # Fame: author alone (or duplicated) is rejected without REST calls
    self_only = await parse_fame_mention_args(context=ctx, args=f"<@{ACTOR_ID}> <@!{ACTOR_ID}>", action="raise")
    assert not self_only.success
    assert isinstance(self_only.error, SelfFameError)
    assert format_fame_error_message(error=self_only.error) == "You cannot raise your own fame!"
    ctx.guild.fetch_member.assert_not_awaited()

    # Fame: 2-person duo (@Alice @Bob) excludes Alice initially but sets include_actor=True
    duo = await parse_fame_mention_args(context=ctx, args=f"<@{ACTOR_ID}> <@{TARGET_1_ID}>", action="raise")
    assert duo.success is True
    assert duo.targets == (bob,)
    assert duo.all_targets == (actor, bob)
    assert duo.include_actor is True
    assert duo.message is None
    ctx.guild.fetch_member.assert_not_awaited()

    # Fame: 3-person party (@Bob @Alice @Carol) preserves order in all_targets and excludes actor from targets
    party = await parse_fame_mention_args(
        context=ctx,
        args=f"<@{TARGET_1_ID}> <@{ACTOR_ID}> <@{TARGET_2_ID}> raid clear",
        action="raise",
    )
    assert party.success is True
    assert party.targets == (bob, carol)
    assert party.all_targets == (bob, actor, carol)
    assert party.include_actor is True
    assert party.message == "raid clear"

    # Defame: self alone or with others is always rejected
    for defame_args in (f"<@{ACTOR_ID}>", f"<@{ACTOR_ID}> <@{TARGET_1_ID}>", f"<@{TARGET_1_ID}> <@{ACTOR_ID}>"):
        res_drop = await parse_fame_mention_args(context=ctx, args=defame_args, action="drop")
        assert not res_drop.success
        assert isinstance(res_drop.error, SelfFameError)
        assert format_fame_error_message(error=res_drop.error) == "You cannot drop your own fame!"


async def test_parse_fame_mention_args_actor_plus_50_others_exceeds_50_cap():
    actor = _make_member(user_id=ACTOR_ID, display_name="Alice")
    base_id = 700000000000000000
    others_50 = [_make_member(user_id=base_id + idx, display_name=f"Player{idx}") for idx in range(50)]
    ctx = _make_context(actor=actor, message_mentions=others_50)

    mentions_50 = " ".join(f"<@{m.id}>" for m in others_50)
    too_many = await parse_fame_mention_args(context=ctx, args=f"<@{ACTOR_ID}> {mentions_50}", action="raise")
    assert not too_many.success
    assert isinstance(too_many.error, FameParseError)
    assert format_fame_error_message(error=too_many.error) == "You can only raise fame for up to 50 users at once."

    mentions_49 = " ".join(f"<@{m.id}>" for m in others_49) if (others_49 := others_50[:49]) else ""
    at_limit = await parse_fame_mention_args(context=ctx, args=f"<@{ACTOR_ID}> {mentions_49}", action="raise")
    assert at_limit.success is True
    assert len(at_limit.targets) == 49
    assert len(at_limit.all_targets) == 50
    assert at_limit.include_actor is True


async def test_parse_fame_mention_args_rejects_bots_system_and_unresolvable_members():
    bot_member = _make_member(user_id=BOT_TARGET_ID, display_name="HelperBot", bot=True)
    system_member = _make_member(user_id=SYSTEM_TARGET_ID, display_name="Discord", system=True)
    human_member = _make_member(user_id=TARGET_1_ID, display_name="Bob")
    user_only = MagicMock(spec=discord.User)
    user_only.id = DEPARTED_ID
    user_only.display_name = "Departed"

    ctx = _make_context(
        guild_members=[human_member],
        message_mentions=[bot_member, system_member, user_only],
    )

    res_bot = await parse_fame_mention_args(
        context=ctx,
        args=f"<@{TARGET_1_ID}> <@{BOT_TARGET_ID}>",
        action="raise",
    )
    assert not res_bot.success
    assert isinstance(res_bot.error, BotTargetError)
    assert format_fame_error_message(error=res_bot.error) == "You cannot raise fame for a bot!"

    res_bot_party = await parse_fame_mention_args(
        context=ctx,
        args=f"<@{ACTOR_ID}> <@{BOT_TARGET_ID}>",
        action="raise",
    )
    assert not res_bot_party.success
    assert isinstance(res_bot_party.error, BotTargetError)
    assert format_fame_error_message(error=res_bot_party.error) == "You cannot raise fame for a bot!"

    res_system = await parse_fame_mention_args(context=ctx, args=f"<@{SYSTEM_TARGET_ID}>", action="drop")
    assert not res_system.success
    assert isinstance(res_system.error, BotTargetError)
    assert format_fame_error_message(error=res_system.error) == "You cannot drop fame for a system account!"

    # Non-Member discord.User in message.mentions triggers guild.fetch_member and fails if departed
    res_missing = await parse_fame_mention_args(
        context=ctx,
        args=f"<@{TARGET_1_ID}> <@{DEPARTED_ID}>",
        action="raise",
    )
    assert not res_missing.success
    assert isinstance(res_missing.error, FameMemberNotFoundError)
    assert format_fame_error_message(error=res_missing.error) == f"Could not find server member <@{DEPARTED_ID}>."
    ctx.guild.fetch_member.assert_awaited_once_with(DEPARTED_ID)


async def test_parse_fame_mention_args_resolves_uncached_member_via_fetch_member():
    fetched_member = _make_member(user_id=TARGET_1_ID, display_name="FetchedBob")
    ctx = _make_context(fetched_members={TARGET_1_ID: fetched_member})

    res = await parse_fame_mention_args(context=ctx, args=f"<@{TARGET_1_ID}> clutch save", action="drop")

    assert res.success is True
    assert res.targets == (fetched_member,)
    assert res.include_actor is False
    assert res.message == "clutch save"
    ctx.guild.fetch_member.assert_awaited_once_with(TARGET_1_ID)


async def test_parse_fame_mention_args_resolves_message_body_mentions_and_sanitizes():
    bob = _make_member(user_id=TARGET_1_ID, display_name="Bob")
    carol = _make_member(user_id=TARGET_2_ID, display_name="Carol")
    cached_dave = MagicMock(spec=discord.User)
    cached_dave.id = TARGET_3_ID
    cached_dave.display_name = "Dave"
    raiders_role = _make_role(role_id=ROLE_ID, name="Raiders")
    raid_channel = _make_channel(channel_id=CHANNEL_ID, name="raid-chat")

    ctx = _make_context(
        guild_members=[bob],
        message_mentions=[carol],
        cached_users=[cached_dave],
        roles=[raiders_role],
        channels=[raid_channel],
    )

    raw = (
        f"<@{TARGET_1_ID}> carried <@!{TARGET_2_ID}> & <@{TARGET_3_ID}> "
        f"with <@&{ROLE_ID}> in <#{CHANNEL_ID}> <:peepoGlad:123456789012345678> "
        f"<t:1700000000:R> @everyone 42 times!"
    )
    res = await parse_fame_mention_args(context=ctx, args=raw, action="raise")

    assert res.success is True
    assert res.targets == (bob,)
    assert res.message == (
        "carried @Carol & @Dave with @Raiders in #raid-chat "
        "<:peepoGlad:123456789012345678> <t:1700000000:R> @everyone 42 times!"
    )


async def test_parse_fame_mention_args_message_body_uncached_fallbacks_avoid_rest_and_cross_guild():
    bob = _make_member(user_id=TARGET_1_ID, display_name="Bob")
    ctx = _make_context(guild_members=[bob])

    raw = f"<@{TARGET_1_ID}> thanks <@{DEPARTED_ID}> from <@&{ROLE_ID}> in <#{OTHER_GUILD_CHANNEL_ID}>"
    res = await parse_fame_mention_args(context=ctx, args=raw, action="raise")

    assert res.success is True
    assert res.message == "thanks @unknown-user from @unknown-role in #unknown-channel"
    ctx.guild.fetch_member.assert_not_awaited()
    ctx.bot.fetch_user.assert_not_awaited()
    ctx.bot.get_channel.assert_not_called()


async def test_parse_fame_mention_args_enforces_message_length_after_mention_resolution_and_blocks_urls():
    bob = _make_member(user_id=TARGET_1_ID, display_name="Bob")
    short_name = _make_member(user_id=TARGET_2_ID, display_name="Al")
    long_name = _make_member(user_id=TARGET_3_ID, display_name="A" * 141)
    ctx = _make_context(guild_members=[bob, short_name, long_name])

    # Raw text is >140 chars because of <@id>, but resolved text ("gg @Al " + 133 chars = 140) passes
    resolved_under = await parse_fame_mention_args(
        context=ctx,
        args=f"<@{TARGET_1_ID}> gg <@{TARGET_2_ID}> " + ("x" * 133),
        action="raise",
    )
    assert resolved_under.success is True
    assert resolved_under.message == "gg @Al " + ("x" * 133)

    # Expanded display name exceeds 140 chars even though raw mention token was only 21 chars
    expanded_over = await parse_fame_mention_args(
        context=ctx,
        args=f"<@{TARGET_1_ID}> hi <@{TARGET_3_ID}>",
        action="raise",
    )
    assert not expanded_over.success
    assert isinstance(expanded_over.error, InvalidFameMessageError)
    assert expanded_over.error.reason == "too_long"
    assert format_fame_error_message(error=expanded_over.error) == (
        f"Message must be {MAX_FAME_MESSAGE_LENGTH} characters or fewer."
    )

    # Invisible-only message collapses to None
    invisible_msg = await parse_fame_mention_args(
        context=ctx,
        args=f"<@{TARGET_1_ID}> \u200b\u200d\ufeff  ",
        action="raise",
    )
    assert invisible_msg.success is True
    assert invisible_msg.message is None

    # URLs and invites are rejected
    for bad_msg in ("check https://example.com", "join discord.gg/abc", "visit www.example.com"):
        bad_res = await parse_fame_mention_args(
            context=ctx,
            args=f"<@{TARGET_1_ID}> {bad_msg}",
            action="raise",
        )
        assert not bad_res.success
        assert isinstance(bad_res.error, InvalidFameMessageError)
        assert bad_res.error.reason == "contains_url_or_invite"
        assert format_fame_error_message(error=bad_res.error) == "Message cannot contain links or server invites."
        assert bad_res.targets == ()


@pytest.mark.parametrize(
    ("args", "expected_id"),
    [
        (f"<@{TARGET_1_ID}>", TARGET_1_ID),
        (f"  <@!{TARGET_1_ID}>\n\t ", TARGET_1_ID),
    ],
)
def test_extract_fame_check_target_id_valid(args: str, expected_id: int):
    assert extract_fame_check_target_id(args=args) == expected_id


@pytest.mark.parametrize(
    ("args", "expected_reason", "expected_fragment"),
    [
        (None, "missing_check_target", "Please mention a user to check"),
        ("", "missing_check_target", "Please mention a user to check"),
        ("   \n\t ", "missing_check_target", "Please mention a user to check"),
        ("Bob", "missing_check_target", "Please mention a user to check"),
        (str(TARGET_1_ID), "missing_check_target", "Please mention a user to check"),
        (f"<#{CHANNEL_ID}>", "missing_check_target", "Please mention a user to check"),
        ("<@12345>", "missing_check_target", "Please mention a user to check"),
        (f"<@&{ROLE_ID}>", "role_target", "You cannot check fame for a role!"),
        ("@everyone", "mass_mention_target", "You cannot check fame for `@everyone` or `@here`!"),
        ("@here", "mass_mention_target", "You cannot check fame for `@everyone` or `@here`!"),
        (f"<@{TARGET_1_ID}> <@{TARGET_2_ID}>", "multiple_check_targets", "Please mention only one user to check"),
        (f"<@{TARGET_1_ID}><@{TARGET_2_ID}>", "multiple_check_targets", "Please mention only one user to check"),
        (f"<@{TARGET_1_ID}>, <@{TARGET_1_ID}>", "multiple_check_targets", "Please mention only one user to check"),
        (f"<@{TARGET_1_ID}> <@&{ROLE_ID}>", "role_target", "You cannot check fame for a role!"),
        (f"<@{TARGET_1_ID}> @everyone", "mass_mention_target", "You cannot check fame for `@everyone` or `@here`!"),
        (f"<@{TARGET_1_ID}> extra text", "invalid_check_usage", "Usage: `fame check @user`"),
        (f"<@{TARGET_1_ID}>,", "invalid_check_usage", "Usage: `fame check @user`"),
    ],
)
def test_extract_fame_check_target_id_rejects_invalid_inputs(
    args: str | None,
    expected_reason: str,
    expected_fragment: str,
):
    with pytest.raises(FameParseError) as exc_info:
        extract_fame_check_target_id(args=args)
    assert exc_info.value.reason == expected_reason
    assert exc_info.value.action == "check"
    assert expected_fragment in format_fame_error_message(error=exc_info.value)


async def test_parse_fame_check_args_resolution_and_bot_allowance():
    ctx_dm = _make_context(in_dm=True)
    dm_res = await parse_fame_check_args(context=ctx_dm, args=f"<@{TARGET_1_ID}>")
    assert not dm_res.success
    assert isinstance(dm_res.error, FameGuildOnlyError)
    assert format_fame_error_message(error=dm_res.error) == GUILD_ONLY_ERROR

    actor = _make_member(user_id=ACTOR_ID, display_name="Alice")
    bob = _make_member(user_id=TARGET_1_ID, display_name="Bob")
    bot_member = _make_member(user_id=BOT_TARGET_ID, display_name="HelperBot", bot=True)
    system_member = _make_member(user_id=SYSTEM_TARGET_ID, display_name="Discord", system=True)
    fetched_carol = _make_member(user_id=TARGET_2_ID, display_name="Carol")

    ctx = _make_context(
        actor=actor,
        guild_members=[bob],
        message_mentions=[bot_member, system_member],
        fetched_members={TARGET_2_ID: fetched_carol},
    )

    self_res = await parse_fame_check_args(context=ctx, args=f"<@{ACTOR_ID}>")
    assert self_res.success is True
    assert self_res.target is actor

    cached_res = await parse_fame_check_args(context=ctx, args=f"<@{TARGET_1_ID}>")
    assert cached_res.success is True
    assert cached_res.target is bob

    bot_res = await parse_fame_check_args(context=ctx, args=f"<@{BOT_TARGET_ID}>")
    assert bot_res.success is True
    assert bot_res.target is bot_member

    system_res = await parse_fame_check_args(context=ctx, args=f"<@{SYSTEM_TARGET_ID}>")
    assert system_res.success is True
    assert system_res.target is system_member
    ctx.guild.fetch_member.assert_not_awaited()

    fetched_res = await parse_fame_check_args(context=ctx, args=f"<@{TARGET_2_ID}>")
    assert fetched_res.success is True
    assert fetched_res.target is fetched_carol
    ctx.guild.fetch_member.assert_awaited_once_with(TARGET_2_ID)

    missing_res = await parse_fame_check_args(context=ctx, args=f"<@{DEPARTED_ID}>")
    assert not missing_res.success
    assert isinstance(missing_res.error, FameMemberNotFoundError)
    assert format_fame_error_message(error=missing_res.error) == f"Could not find server member <@{DEPARTED_ID}>."
