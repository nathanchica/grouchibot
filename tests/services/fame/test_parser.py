from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ext import commands

from services.errors import CommonErrorCode
from services.fame.errors import FameError, FameErrorCode
from services.fame.parser import (
    MAX_FAME_TARGETS,
    FameAction,
    FameCheckParseResult,
    FameMentionParseResult,
    extract_fame_check_target_id,
    extract_leading_fame_targets,
    parse_fame_check_args,
    parse_fame_mention_args,
    resolve_message_mentions,
)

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
    member.display_name = display_name if display_name is not None else f"User{user_id}"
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


def test_parse_result_success_properties():
    member = _make_member(user_id=TARGET_1_ID)
    assert FameMentionParseResult(targets=(member,), all_targets=(member,)).success is True
    assert FameMentionParseResult(targets=(), error=None).success is False
    assert FameMentionParseResult(targets=(member,), error=FameError.guild_only()).success is False

    assert FameCheckParseResult(target=member).success is True
    assert FameCheckParseResult(target=None).success is False
    assert FameCheckParseResult(target=member, error=FameError.guild_only()).success is False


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
        (f"<@{TARGET_1_ID}> @everyone_squad gg", [TARGET_1_ID], "@everyone_squad gg"),
    ],
)
def test_extract_leading_fame_targets_valid_formats(args: str, expected_ids: list[int], expected_raw_msg: str):
    target_ids, raw_message = extract_leading_fame_targets(args=args, action="raise")
    assert target_ids == expected_ids
    assert raw_message == expected_raw_msg


@pytest.mark.parametrize("action", ["raise", "drop"])
@pytest.mark.parametrize(
    ("args", "expected_code"),
    [
        (None, FameErrorCode.PARSE_MISSING_TARGETS),
        ("", FameErrorCode.PARSE_MISSING_TARGETS),
        ("   \n\t ", FameErrorCode.PARSE_MISSING_TARGETS),
        ("Jake", FameErrorCode.PARSE_MISSING_TARGETS),
        (str(TARGET_1_ID), FameErrorCode.PARSE_MISSING_TARGETS),
        (f"<#{CHANNEL_ID}>", FameErrorCode.PARSE_MISSING_TARGETS),
        (f", <@{TARGET_1_ID}>", FameErrorCode.PARSE_MISSING_TARGETS),
        ("<@12345>", FameErrorCode.PARSE_MISSING_TARGETS),
        (f"<@&{ROLE_ID}>", FameErrorCode.PARSE_ROLE_TARGET),
        (f"<@{TARGET_1_ID}> <@&{ROLE_ID}>", FameErrorCode.PARSE_ROLE_TARGET),
        (f"<@{TARGET_1_ID}>, <@&{ROLE_ID}> great carry", FameErrorCode.PARSE_ROLE_TARGET),
        ("@everyone", FameErrorCode.PARSE_MASS_MENTION_TARGET),
        ("@here", FameErrorCode.PARSE_MASS_MENTION_TARGET),
        (f"<@{TARGET_1_ID}> @everyone", FameErrorCode.PARSE_MASS_MENTION_TARGET),
        (f"<@{TARGET_1_ID}>, @here thanks", FameErrorCode.PARSE_MASS_MENTION_TARGET),
        (f"<@{TARGET_1_ID}> @Everyone", FameErrorCode.PARSE_MASS_MENTION_TARGET),
    ],
)
def test_extract_leading_fame_targets_rejects_invalid_targets(
    action: FameAction, args: str | None, expected_code: FameErrorCode
):
    with pytest.raises(FameError) as exc_info:
        extract_leading_fame_targets(args=args, action=action)
    assert exc_info.value.code is expected_code
    assert exc_info.value.context.action == action


def test_extract_leading_fame_targets_rejects_unsupported_action():
    with pytest.raises(ValueError, match="Unsupported fame action"):
        extract_leading_fame_targets(args=f"<@{TARGET_1_ID}>", action="set")  # type: ignore[arg-type]


async def test_parse_fame_mention_args_guards_dm_author_and_action():
    ctx_dm = _make_context(in_dm=True)
    res_dm = await parse_fame_mention_args(context=ctx_dm, args=f"<@{TARGET_1_ID}>", action="raise")
    assert not res_dm.success
    assert isinstance(res_dm.error, FameError)
    assert res_dm.error.code is CommonErrorCode.GUILD_ONLY

    with pytest.raises(ValueError, match="Unsupported fame action"):
        await parse_fame_mention_args(context=ctx_dm, args=f"<@{TARGET_1_ID}>", action="check")  # type: ignore[arg-type]

    no_author_ctx = _make_context()
    no_author_ctx.author = None
    with pytest.raises(ValueError, match=r"context\.author is required"):
        await parse_fame_mention_args(context=no_author_ctx, args=f"<@{TARGET_1_ID}>", action="raise")


async def test_parse_fame_mention_args_single_multi_and_50_target_cap():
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
    assert res.targets == (m2, m1, m3)
    assert res.all_targets == (m2, m1, m3)
    assert res.include_actor is False
    assert res.message == "helping learn a boss"
    ctx.guild.fetch_member.assert_not_awaited()

    base_id = 700000000000000000
    members_50 = [_make_member(user_id=base_id + idx, display_name=f"Player{idx}") for idx in range(MAX_FAME_TARGETS)]
    ctx_50 = _make_context(message_mentions=members_50)
    mentions_50 = " ".join(f"<@{m.id}>" for m in members_50)

    res_50 = await parse_fame_mention_args(
        context=ctx_50,
        args=f"{mentions_50} <@{members_50[0].id}> full raid!",
        action="raise",
    )
    assert res_50.success is True
    assert len(res_50.targets) == MAX_FAME_TARGETS
    assert res_50.message == "full raid!"

    extra_51 = base_id + MAX_FAME_TARGETS
    res_51 = await parse_fame_mention_args(context=ctx_50, args=f"{mentions_50} <@{extra_51}>", action="drop")
    assert not res_51.success
    assert isinstance(res_51.error, FameError)
    assert res_51.error.code is FameErrorCode.PARSE_TOO_MANY_TARGETS
    assert res_51.error.context.action == "drop"
    assert res_51.error.context.max_targets == MAX_FAME_TARGETS


async def test_parse_fame_mention_args_actor_self_inclusion_fame_vs_defame():
    actor = _make_member(user_id=ACTOR_ID, display_name="Alice")
    bob = _make_member(user_id=TARGET_1_ID, display_name="Bob")
    carol = _make_member(user_id=TARGET_2_ID, display_name="Carol")
    ctx = _make_context(actor=actor, message_mentions=[bob, carol])

    self_only = await parse_fame_mention_args(context=ctx, args=f"<@{ACTOR_ID}> <@!{ACTOR_ID}>", action="raise")
    assert not self_only.success
    assert isinstance(self_only.error, FameError)
    assert self_only.error.code is FameErrorCode.SELF_FAME
    ctx.guild.fetch_member.assert_not_awaited()

    duo = await parse_fame_mention_args(context=ctx, args=f"<@{ACTOR_ID}> <@{TARGET_1_ID}>", action="raise")
    assert duo.success is True
    assert duo.targets == (bob,)
    assert duo.all_targets == (actor, bob)
    assert duo.include_actor is True
    assert duo.message is None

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

    for defame_args in (f"<@{ACTOR_ID}>", f"<@{ACTOR_ID}> <@{TARGET_1_ID}>", f"<@{TARGET_1_ID}> <@{ACTOR_ID}>"):
        res_drop = await parse_fame_mention_args(context=ctx, args=defame_args, action="drop")
        assert not res_drop.success
        assert isinstance(res_drop.error, FameError)
        assert res_drop.error.code is FameErrorCode.SELF_FAME
        assert res_drop.error.context.action == "drop"

    base_id = 700000000000000000
    others_50 = [_make_member(user_id=base_id + idx, display_name=f"Player{idx}") for idx in range(MAX_FAME_TARGETS)]
    cap_ctx = _make_context(actor=actor, message_mentions=others_50)
    mentions_50 = " ".join(f"<@{m.id}>" for m in others_50)
    too_many = await parse_fame_mention_args(context=cap_ctx, args=f"<@{ACTOR_ID}> {mentions_50}", action="raise")
    assert not too_many.success
    assert isinstance(too_many.error, FameError)
    assert too_many.error.code is FameErrorCode.PARSE_TOO_MANY_TARGETS

    mentions_49 = " ".join(f"<@{m.id}>" for m in others_50[: MAX_FAME_TARGETS - 1])
    at_limit = await parse_fame_mention_args(context=cap_ctx, args=f"<@{ACTOR_ID}> {mentions_49}", action="raise")
    assert at_limit.success is True
    assert len(at_limit.targets) == MAX_FAME_TARGETS - 1
    assert len(at_limit.all_targets) == MAX_FAME_TARGETS
    assert at_limit.include_actor is True


async def test_parse_fame_mention_args_rejects_bots_system_and_missing_and_fetches_uncached():
    bot_member = _make_member(user_id=BOT_TARGET_ID, display_name="HelperBot", bot=True)
    system_member = _make_member(user_id=SYSTEM_TARGET_ID, display_name="Discord", system=True)
    human_member = _make_member(user_id=TARGET_1_ID, display_name="Bob")
    fetched_carol = _make_member(user_id=TARGET_2_ID, display_name="Carol")
    user_only = MagicMock(spec=discord.User)
    user_only.id = DEPARTED_ID

    ctx = _make_context(
        guild_members=[human_member],
        message_mentions=[bot_member, system_member, user_only],
        fetched_members={TARGET_2_ID: fetched_carol},
    )

    res_bot = await parse_fame_mention_args(context=ctx, args=f"<@{TARGET_1_ID}> <@{BOT_TARGET_ID}>", action="raise")
    assert not res_bot.success
    assert isinstance(res_bot.error, FameError)
    assert res_bot.error.code is FameErrorCode.BOT_TARGET
    assert res_bot.error.context.is_system is False

    res_system = await parse_fame_mention_args(context=ctx, args=f"<@{SYSTEM_TARGET_ID}>", action="drop")
    assert not res_system.success
    assert isinstance(res_system.error, FameError)
    assert res_system.error.code is FameErrorCode.BOT_TARGET
    assert res_system.error.context.is_system is True

    res_missing = await parse_fame_mention_args(
        context=ctx,
        args=f"<@{TARGET_1_ID}> <@{DEPARTED_ID}>",
        action="raise",
    )
    assert not res_missing.success
    assert isinstance(res_missing.error, FameError)
    assert res_missing.error.code is FameErrorCode.MEMBER_NOT_FOUND
    assert res_missing.error.context.user_id == DEPARTED_ID
    ctx.guild.fetch_member.assert_awaited_once_with(DEPARTED_ID)

    res_fetched = await parse_fame_mention_args(context=ctx, args=f"<@{TARGET_2_ID}> clutch save", action="drop")
    assert res_fetched.success is True
    assert res_fetched.targets == (fetched_carol,)
    assert res_fetched.message == "clutch save"


def test_resolve_message_mentions_uses_local_caches_and_fallbacks():
    bob = _make_member(user_id=TARGET_1_ID, display_name="Bob")
    carol = _make_member(user_id=TARGET_2_ID, display_name="Carol")
    cached_dave = MagicMock(spec=discord.User, id=TARGET_3_ID, display_name="Dave")
    blank_name_member = _make_member(user_id=BOT_TARGET_ID, display_name="   ")
    raiders_role = _make_role(role_id=ROLE_ID, name="Raiders")
    mention_role = _make_role(role_id=ROLE_ID + 1, name="MentionedRole")
    raid_channel = _make_channel(channel_id=CHANNEL_ID, name="raid-chat")
    mention_channel = _make_channel(channel_id=CHANNEL_ID + 1, name="mentioned-ch")

    ctx = _make_context(
        guild_members=[bob, blank_name_member],
        message_mentions=[carol],
        cached_users=[cached_dave],
        roles=[raiders_role],
        role_mentions=[mention_role],
        channels=[raid_channel],
        channel_mentions=[mention_channel],
    )

    resolved = resolve_message_mentions(
        message=(
            f"<@{TARGET_1_ID}> <@!{TARGET_2_ID}> <@{TARGET_3_ID}> <@{BOT_TARGET_ID}> <@{DEPARTED_ID}> "
            f"<@&{ROLE_ID}> <@&{ROLE_ID + 1}> <@&{ROLE_ID + 2}> "
            f"<#{CHANNEL_ID}> <#{CHANNEL_ID + 1}> <#{OTHER_GUILD_CHANNEL_ID}>"
        ),
        context=ctx,
    )
    assert resolved == (
        "@Bob @Carol @Dave @unknown-user @unknown-user "
        "@Raiders @MentionedRole @unknown-role "
        "#raid-chat #mentioned-ch #unknown-channel"
    )
    ctx.guild.fetch_member.assert_not_called()
    ctx.bot.fetch_user.assert_not_called()
    ctx.bot.get_channel.assert_not_called()


async def test_parse_fame_mention_args_message_validation():
    bob = _make_member(user_id=TARGET_1_ID, display_name="Bob")
    short_name = _make_member(user_id=TARGET_2_ID, display_name="Al")
    long_name = _make_member(user_id=TARGET_3_ID, display_name="A" * 141)
    ctx = _make_context(guild_members=[bob, short_name, long_name])

    resolved_under = await parse_fame_mention_args(
        context=ctx,
        args=f"<@{TARGET_1_ID}> gg <@{TARGET_2_ID}> " + ("x" * 133),
        action="raise",
    )
    assert resolved_under.success is True
    assert resolved_under.message == "gg @Al " + ("x" * 133)

    expanded_over = await parse_fame_mention_args(
        context=ctx,
        args=f"<@{TARGET_1_ID}> hi <@{TARGET_3_ID}>",
        action="raise",
    )
    assert not expanded_over.success
    assert isinstance(expanded_over.error, FameError)
    assert expanded_over.error.code is FameErrorCode.MESSAGE_TOO_LONG

    invisible_msg = await parse_fame_mention_args(
        context=ctx,
        args=f"<@{TARGET_1_ID}> \u200b\u200d\ufeff  ",
        action="raise",
    )
    assert invisible_msg.success is True
    assert invisible_msg.message is None

    for bad_msg in ("check https://example.com", "join discord.gg/abc", "visit www.example.com"):
        bad_res = await parse_fame_mention_args(context=ctx, args=f"<@{TARGET_1_ID}> {bad_msg}", action="raise")
        assert not bad_res.success
        assert isinstance(bad_res.error, FameError)
        assert bad_res.error.code is FameErrorCode.MESSAGE_CONTAINS_URL_OR_INVITE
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
    ("args", "expected_code"),
    [
        (None, FameErrorCode.PARSE_MISSING_CHECK_TARGET),
        ("", FameErrorCode.PARSE_MISSING_CHECK_TARGET),
        ("   \n\t ", FameErrorCode.PARSE_MISSING_CHECK_TARGET),
        ("Bob", FameErrorCode.PARSE_MISSING_CHECK_TARGET),
        (str(TARGET_1_ID), FameErrorCode.PARSE_MISSING_CHECK_TARGET),
        (f"<#{CHANNEL_ID}>", FameErrorCode.PARSE_MISSING_CHECK_TARGET),
        ("<@12345>", FameErrorCode.PARSE_MISSING_CHECK_TARGET),
        (f"<@&{ROLE_ID}>", FameErrorCode.PARSE_ROLE_TARGET),
        ("@everyone", FameErrorCode.PARSE_MASS_MENTION_TARGET),
        ("@here", FameErrorCode.PARSE_MASS_MENTION_TARGET),
        (f"<@{TARGET_1_ID}> <@{TARGET_2_ID}>", FameErrorCode.PARSE_MULTIPLE_CHECK_TARGETS),
        (f"<@{TARGET_1_ID}><@{TARGET_2_ID}>", FameErrorCode.PARSE_MULTIPLE_CHECK_TARGETS),
        (f"<@{TARGET_1_ID}>, <@{TARGET_1_ID}>", FameErrorCode.PARSE_MULTIPLE_CHECK_TARGETS),
        (f"<@{TARGET_1_ID}> <@&{ROLE_ID}>", FameErrorCode.PARSE_ROLE_TARGET),
        (f"<@{TARGET_1_ID}> @everyone", FameErrorCode.PARSE_MASS_MENTION_TARGET),
        (f"<@{TARGET_1_ID}> extra text", FameErrorCode.PARSE_INVALID_CHECK_USAGE),
        (f"<@{TARGET_1_ID}>,", FameErrorCode.PARSE_INVALID_CHECK_USAGE),
    ],
)
def test_extract_fame_check_target_id_rejects_invalid_inputs(args: str | None, expected_code: FameErrorCode):
    with pytest.raises(FameError) as exc_info:
        extract_fame_check_target_id(args=args)
    assert exc_info.value.code is expected_code
    assert exc_info.value.context.action == "check"


async def test_parse_fame_check_args_resolution_and_errors():
    ctx_dm = _make_context(in_dm=True)
    dm_res = await parse_fame_check_args(context=ctx_dm, args=f"<@{TARGET_1_ID}>")
    assert not dm_res.success
    assert isinstance(dm_res.error, FameError)
    assert dm_res.error.code is CommonErrorCode.GUILD_ONLY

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

    bad_parse = await parse_fame_check_args(context=ctx, args=None)
    assert not bad_parse.success
    assert isinstance(bad_parse.error, FameError)
    assert bad_parse.error.code is FameErrorCode.PARSE_MISSING_CHECK_TARGET

    assert (await parse_fame_check_args(context=ctx, args=f"<@{ACTOR_ID}>")).target is actor
    assert (await parse_fame_check_args(context=ctx, args=f"<@{TARGET_1_ID}>")).target is bob
    assert (await parse_fame_check_args(context=ctx, args=f"<@{BOT_TARGET_ID}>")).target is bot_member
    assert (await parse_fame_check_args(context=ctx, args=f"<@{SYSTEM_TARGET_ID}>")).target is system_member
    ctx.guild.fetch_member.assert_not_awaited()

    fetched_res = await parse_fame_check_args(context=ctx, args=f"<@{TARGET_2_ID}>")
    assert fetched_res.success is True
    assert fetched_res.target is fetched_carol
    ctx.guild.fetch_member.assert_awaited_once_with(TARGET_2_ID)

    missing_res = await parse_fame_check_args(context=ctx, args=f"<@{DEPARTED_ID}>")
    assert not missing_res.success
    assert isinstance(missing_res.error, FameError)
    assert missing_res.error.code is FameErrorCode.MEMBER_NOT_FOUND
    assert missing_res.error.context.user_id == DEPARTED_ID
