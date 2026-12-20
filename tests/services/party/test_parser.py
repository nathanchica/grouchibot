from typing import Literal
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ext import commands

from data.party.constants import PARTY_MAX_LEADERS, PARTY_MAX_MEMBERS, PARTY_RESERVED_ALIASES
from services.errors import CommonErrorCode
from services.party.errors import PartyError, PartyErrorCode
from services.party.parser import (
    ParsedPartyMentionCommand,
    ParsedPartySyntax,
    PartyMentionParseResult,
    extract_party_add_target_ids,
    extract_party_target_ids,
    extract_single_party_target_id,
    parse_party_command_syntax,
    parse_party_mention_args,
)
from tests.services.party.helpers import assert_party_error_context

ACTOR_ID = 100000000000000001
TARGET_1_ID = 200000000000000001
TARGET_2_ID = 200000000000000002
TARGET_3_ID = 200000000000000003
BOT_ID = 300000000000000001
SYSTEM_ID = 300000000000000002
ROLE_ID = 400000000000000001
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
    return role


def _make_context(
    *,
    actor: MagicMock | None = None,
    guild_members: list[MagicMock] | None = None,
    message_mentions: list[MagicMock] | None = None,
    roles: list[MagicMock] | None = None,
    role_mentions: list[MagicMock] | None = None,
    cached_users: list[MagicMock] | None = None,
    fetched_members: dict[int, MagicMock] | None = None,
    in_dm: bool = False,
) -> MagicMock:
    resolved_actor = actor if actor is not None else _make_member(user_id=ACTOR_ID, display_name="Alice")
    member_map = {member.id: member for member in (guild_members or [])}
    role_map = {role.id: role for role in (roles or [])}
    user_map = {user.id: user for user in (cached_users or [])}
    fetch_map = fetched_members or {}

    bot = MagicMock(spec=commands.Bot)
    bot.intents = discord.Intents.default()
    bot.get_user = MagicMock(side_effect=lambda uid: user_map.get(uid))
    bot.fetch_user = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Not found"))

    guild: MagicMock | None = None
    if not in_dm:
        guild = MagicMock(spec=discord.Guild)
        guild.id = 111000000000000001
        guild.get_member = MagicMock(side_effect=lambda uid: member_map.get(uid))
        guild.get_role = MagicMock(side_effect=lambda rid: role_map.get(rid))

        async def _fetch_member(uid: int) -> MagicMock:
            if uid in fetch_map:
                return fetch_map[uid]
            raise discord.NotFound(MagicMock(status=404), "Unknown Member")

        guild.fetch_member = AsyncMock(side_effect=_fetch_member)

    message = MagicMock(spec=discord.Message)
    message.mentions = message_mentions or []
    message.role_mentions = role_mentions or []

    ctx = MagicMock(spec=commands.Context)
    ctx.bot = bot
    ctx.guild = guild
    ctx.author = resolved_actor
    ctx.message = message
    return ctx


def test_parse_result_success_property():
    cmd = ParsedPartyMentionCommand(action="list")
    assert PartyMentionParseResult(command=cmd).success is True
    assert PartyMentionParseResult(command=None).success is False
    assert (
        PartyMentionParseResult(
            command=cmd,
            error=PartyError.guild_only(),
        ).success
        is False
    )


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (None, ParsedPartySyntax(action="help")),
        ("", ParsedPartySyntax(action="help")),
        ("   \n\t ", ParsedPartySyntax(action="help")),
        ("help", ParsedPartySyntax(action="help")),
        ("  HELP ", ParsedPartySyntax(action="help")),
        ("create", ParsedPartySyntax(action="create")),
        ("Create", ParsedPartySyntax(action="create")),
        ("list", ParsedPartySyntax(action="list")),
        ("LIST", ParsedPartySyntax(action="list")),
        ("Boss_1", ParsedPartySyntax(action="view", alias="boss_1")),
        ("view Boss_1", ParsedPartySyntax(action="view", alias="boss_1")),
        ("Boss_1 view", ParsedPartySyntax(action="view", alias="boss_1")),
        ("join Lucid", ParsedPartySyntax(action="join", alias="lucid")),
        ("Lucid JOIN", ParsedPartySyntax(action="join", alias="lucid")),
        ("leave Lucid", ParsedPartySyntax(action="leave", alias="lucid")),
        ("Lucid leave", ParsedPartySyntax(action="leave", alias="lucid")),
        ("lucid self", ParsedPartySyntax(action="self", alias="lucid")),
        ("lucid availability", ParsedPartySyntax(action="availability", alias="lucid", raw_when=None)),
        ("lucid avail", ParsedPartySyntax(action="availability", alias="lucid", raw_when=None)),
        ("LUCID AVAIL   ", ParsedPartySyntax(action="availability", alias="lucid", raw_when=None)),
        ("lucid avail in 2hrs", ParsedPartySyntax(action="availability", alias="lucid", raw_when="in 2hrs")),
        (
            "lucid availability tomorrow 6pm",
            ParsedPartySyntax(action="availability", alias="lucid", raw_when="tomorrow 6pm"),
        ),
        ("lucid EDIT", ParsedPartySyntax(action="edit", alias="lucid")),
        ("lucid delete", ParsedPartySyntax(action="delete", alias="lucid")),
        ("lucid add", ParsedPartySyntax(action="add", alias="lucid")),
        ("Lucid ADD   ", ParsedPartySyntax(action="add", alias="lucid")),
        (
            f"lucid add <@{TARGET_2_ID}>, <@!{TARGET_1_ID}> <@{TARGET_2_ID}>",
            ParsedPartySyntax(action="add", alias="lucid", target_user_ids=(TARGET_2_ID, TARGET_1_ID)),
        ),
        (
            f"lucid remove <@{TARGET_1_ID}>",
            ParsedPartySyntax(action="remove", alias="lucid", target_user_ids=(TARGET_1_ID,)),
        ),
        (
            f"lucid KICK <@!{TARGET_1_ID}>",
            ParsedPartySyntax(action="remove", alias="lucid", target_user_ids=(TARGET_1_ID,)),
        ),
        (
            f"lucid promote <@{TARGET_2_ID}>, <@!{TARGET_1_ID}> <@{TARGET_2_ID}>",
            ParsedPartySyntax(action="promote", alias="lucid", target_user_ids=(TARGET_2_ID, TARGET_1_ID)),
        ),
        (
            f"lucid DEMOTE <@{TARGET_1_ID}> <@{TARGET_2_ID}>",
            ParsedPartySyntax(action="demote", alias="lucid", target_user_ids=(TARGET_1_ID, TARGET_2_ID)),
        ),
    ],
)
def test_parse_party_command_syntax_valid_routing(args: str | None, expected: ParsedPartySyntax):
    assert parse_party_command_syntax(args=args) == expected


@pytest.mark.parametrize(
    ("args", "expected_code", "expected_action"),
    [
        ("view", PartyErrorCode.PARSE_MISSING_ALIAS, "view"),
        ("join", PartyErrorCode.PARSE_MISSING_ALIAS, "join"),
        ("leave", PartyErrorCode.PARSE_MISSING_ALIAS, "leave"),
        ("help extra", PartyErrorCode.PARSE_UNEXPECTED_ARGS, "help"),
        ("create my party", PartyErrorCode.PARSE_UNEXPECTED_ARGS, "create"),
        ("list all", PartyErrorCode.PARSE_UNEXPECTED_ARGS, "list"),
        ("join lucid extra", PartyErrorCode.PARSE_UNEXPECTED_ARGS, "join"),
        ("leave lucid extra", PartyErrorCode.PARSE_UNEXPECTED_ARGS, "leave"),
        ("view lucid extra", PartyErrorCode.PARSE_UNEXPECTED_ARGS, "view"),
        ("lucid view extra", PartyErrorCode.PARSE_UNEXPECTED_ARGS, "view"),
        ("lucid join extra", PartyErrorCode.PARSE_UNEXPECTED_ARGS, "join"),
        ("lucid leave extra", PartyErrorCode.PARSE_UNEXPECTED_ARGS, "leave"),
        ("lucid self extra", PartyErrorCode.PARSE_UNEXPECTED_ARGS, "self"),
        ("lucid edit extra", PartyErrorCode.PARSE_UNEXPECTED_ARGS, "edit"),
        ("lucid delete extra", PartyErrorCode.PARSE_UNEXPECTED_ARGS, "delete"),
        ("self", PartyErrorCode.PARSE_ALIAS_FIRST_USAGE, "self"),
        ("avail lucid", PartyErrorCode.PARSE_ALIAS_FIRST_USAGE, "availability"),
        ("availability lucid in 2hrs", PartyErrorCode.PARSE_ALIAS_FIRST_USAGE, "availability"),
        ("add @user", PartyErrorCode.PARSE_ALIAS_FIRST_USAGE, "add"),
        ("remove @user", PartyErrorCode.PARSE_ALIAS_FIRST_USAGE, "remove"),
        ("kick @user", PartyErrorCode.PARSE_ALIAS_FIRST_USAGE, "remove"),
        ("edit lucid", PartyErrorCode.PARSE_ALIAS_FIRST_USAGE, "edit"),
        ("promote @user", PartyErrorCode.PARSE_ALIAS_FIRST_USAGE, "promote"),
        ("demote @user", PartyErrorCode.PARSE_ALIAS_FIRST_USAGE, "demote"),
        ("delete lucid", PartyErrorCode.PARSE_ALIAS_FIRST_USAGE, "delete"),
        ("lucid unknown", PartyErrorCode.PARSE_UNKNOWN_ACTION, "unknown"),
    ],
)
def test_parse_party_command_syntax_rejects_invalid_routing(
    args: str,
    expected_code: PartyErrorCode,
    expected_action: str,
):
    with pytest.raises(PartyError) as exc_info:
        parse_party_command_syntax(args=args)
    assert exc_info.value.code is expected_code
    assert assert_party_error_context(exc_info.value).action == expected_action


def test_parse_party_command_syntax_rejects_reserved_and_invalid_aliases():
    for reserved in PARTY_RESERVED_ALIASES:
        with pytest.raises(PartyError) as exc_info:
            parse_party_command_syntax(args=f"join {reserved}")
        assert exc_info.value.code is PartyErrorCode.ALIAS_RESERVED

    for bad_alias in ("too_long_9", "bad!alias", f"<@{TARGET_1_ID}>"):
        with pytest.raises(PartyError) as exc_info:
            parse_party_command_syntax(args=bad_alias)
        assert exc_info.value.code is PartyErrorCode.ALIAS_INVALID_FORMAT


@pytest.mark.parametrize(
    ("args", "expected_code"),
    [
        (None, PartyErrorCode.PARSE_MISSING_TARGETS),
        ("", PartyErrorCode.PARSE_MISSING_TARGETS),
        ("   ", PartyErrorCode.PARSE_MISSING_TARGETS),
        ("Alice", PartyErrorCode.PARSE_MISSING_TARGETS),
        (str(TARGET_1_ID), PartyErrorCode.PARSE_MISSING_TARGETS),
        ("<@12345>", PartyErrorCode.PARSE_MISSING_TARGETS),
        (f", <@{TARGET_1_ID}>", PartyErrorCode.PARSE_MISSING_TARGETS),
        (f"<@&{ROLE_ID}>", PartyErrorCode.PARSE_ROLE_TARGET),
        (f"<@{TARGET_1_ID}> <@&{ROLE_ID}>", PartyErrorCode.PARSE_ROLE_TARGET),
        ("@everyone", PartyErrorCode.PARSE_MASS_MENTION_TARGET),
        (f"<@{TARGET_1_ID}>, @here", PartyErrorCode.PARSE_MASS_MENTION_TARGET),
        (f"<@{TARGET_1_ID}> extra", PartyErrorCode.PARSE_INVALID_TARGET_USAGE),
        (f"<@{TARGET_1_ID}>,", PartyErrorCode.PARSE_INVALID_TARGET_USAGE),
        (f"<@{TARGET_1_ID}>, <@{TARGET_2_ID}>,", PartyErrorCode.PARSE_INVALID_TARGET_USAGE),
        (f"<@{TARGET_1_ID}>,, <@{TARGET_2_ID}>", PartyErrorCode.PARSE_INVALID_TARGET_USAGE),
    ],
)
def test_extract_party_add_target_ids_rejects_invalid_mentions(args: str | None, expected_code: PartyErrorCode):
    with pytest.raises(PartyError) as exc_info:
        extract_party_add_target_ids(args=args, alias="boss")
    assert exc_info.value.code is expected_code
    assert assert_party_error_context(exc_info.value).action == "add"


def test_extract_party_add_target_ids_enforces_max_members():
    base = 700000000000000000
    too_many = " ".join(f"<@{base + i}>" for i in range(PARTY_MAX_MEMBERS + 1))
    with pytest.raises(PartyError) as exc_info:
        extract_party_add_target_ids(args=too_many, alias="boss")
    assert exc_info.value.code is PartyErrorCode.PARSE_TOO_MANY_TARGETS
    assert assert_party_error_context(exc_info.value).limit == PARTY_MAX_MEMBERS


@pytest.mark.parametrize("action", ["promote", "demote"])
def test_extract_party_leader_target_ids_enforces_max_leaders(action: Literal["promote", "demote"]):
    base = 700000000000000000
    too_many = " ".join(f"<@{base + i}>" for i in range(PARTY_MAX_LEADERS + 1))
    with pytest.raises(PartyError) as exc_info:
        extract_party_target_ids(
            args=too_many,
            action=action,
            alias="boss",
            max_targets=PARTY_MAX_LEADERS,
        )
    assert exc_info.value.code is PartyErrorCode.PARSE_TOO_MANY_TARGETS
    err_ctx = assert_party_error_context(exc_info.value)
    assert err_ctx.action == action
    assert err_ctx.limit == PARTY_MAX_LEADERS


@pytest.mark.parametrize("action", ["remove"])
@pytest.mark.parametrize(
    ("args", "expected_code"),
    [
        (None, PartyErrorCode.PARSE_MISSING_TARGETS),
        ("", PartyErrorCode.PARSE_MISSING_TARGETS),
        ("Bob", PartyErrorCode.PARSE_MISSING_TARGETS),
        (str(TARGET_1_ID), PartyErrorCode.PARSE_MISSING_TARGETS),
        ("<@12345>", PartyErrorCode.PARSE_MISSING_TARGETS),
        (f"<@&{ROLE_ID}>", PartyErrorCode.PARSE_ROLE_TARGET),
        ("@everyone", PartyErrorCode.PARSE_MASS_MENTION_TARGET),
        ("@here", PartyErrorCode.PARSE_MASS_MENTION_TARGET),
        (f"<@{TARGET_1_ID}> <@{TARGET_2_ID}>", PartyErrorCode.PARSE_MULTIPLE_TARGETS),
        (f"<@{TARGET_1_ID}><@{TARGET_2_ID}>", PartyErrorCode.PARSE_MULTIPLE_TARGETS),
        (f"<@{TARGET_1_ID}>, <@{TARGET_1_ID}>", PartyErrorCode.PARSE_MULTIPLE_TARGETS),
        (f"<@{TARGET_1_ID}> <@&{ROLE_ID}>", PartyErrorCode.PARSE_ROLE_TARGET),
        (f"<@{TARGET_1_ID}> @everyone", PartyErrorCode.PARSE_MASS_MENTION_TARGET),
        (f"<@{TARGET_1_ID}> extra", PartyErrorCode.PARSE_INVALID_TARGET_USAGE),
        (f"<@{TARGET_1_ID}>,", PartyErrorCode.PARSE_INVALID_TARGET_USAGE),
    ],
)
def test_extract_single_party_target_id_rejects_invalid_mentions(
    action: Literal["remove"],
    args: str | None,
    expected_code: PartyErrorCode,
):
    with pytest.raises(PartyError) as exc_info:
        extract_single_party_target_id(args=args, action=action, alias="boss")
    assert exc_info.value.code is expected_code
    assert assert_party_error_context(exc_info.value).action == action


async def test_parse_party_mention_args_guards_dm_and_author():
    dm_ctx = _make_context(in_dm=True)
    dm_res = await parse_party_mention_args(context=dm_ctx, args="list")
    assert not dm_res.success
    assert isinstance(dm_res.error, PartyError)
    assert dm_res.error.code is CommonErrorCode.GUILD_ONLY

    no_author_ctx = _make_context()
    no_author_ctx.author = None
    with pytest.raises(ValueError, match=r"context\.author is required"):
        await parse_party_mention_args(context=no_author_ctx, args="list")


async def test_parse_party_mention_args_resolves_add_promote_demote_and_remove():
    actor = _make_member(user_id=ACTOR_ID, display_name="Alice")
    bob = _make_member(user_id=TARGET_1_ID, display_name="Bob")
    fetched_carol = _make_member(user_id=TARGET_2_ID, display_name="Carol")
    bot_member = _make_member(user_id=BOT_ID, display_name="HelperBot", bot=True)
    system_member = _make_member(user_id=SYSTEM_ID, display_name="System", system=True)

    ctx = _make_context(
        actor=actor,
        guild_members=[bob],
        message_mentions=[bot_member, system_member],
        fetched_members={TARGET_2_ID: fetched_carol},
    )

    add_no_targets = await parse_party_mention_args(context=ctx, args="Lucid add")
    assert add_no_targets.success is True
    assert add_no_targets.command == ParsedPartyMentionCommand(
        action="add",
        alias="lucid",
        targets=(),
    )
    ctx.guild.fetch_member.assert_not_awaited()

    add_invalid_no_mentions = await parse_party_mention_args(context=ctx, args="Lucid add Alice")
    assert not add_invalid_no_mentions.success
    assert isinstance(add_invalid_no_mentions.error, PartyError)
    assert add_invalid_no_mentions.error.code is PartyErrorCode.PARSE_MISSING_TARGETS

    add_res = await parse_party_mention_args(
        context=ctx,
        args=f"Lucid add <@{ACTOR_ID}> <@{TARGET_1_ID}> <@{TARGET_2_ID}>",
    )
    assert add_res.success is True
    assert add_res.command == ParsedPartyMentionCommand(
        action="add",
        alias="lucid",
        targets=(actor, bob, fetched_carol),
    )

    missing_add = await parse_party_mention_args(context=ctx, args=f"Lucid add <@{DEPARTED_ID}>")
    assert not missing_add.success
    assert isinstance(missing_add.error, PartyError)
    assert missing_add.error.code is PartyErrorCode.MEMBER_NOT_FOUND
    assert assert_party_error_context(missing_add.error).user_id == str(DEPARTED_ID)

    bot_add = await parse_party_mention_args(context=ctx, args=f"Lucid add <@{BOT_ID}>")
    assert not bot_add.success
    assert isinstance(bot_add.error, PartyError)
    assert bot_add.error.code is PartyErrorCode.BOT_TARGET
    assert assert_party_error_context(bot_add.error).is_system is False

    sys_promote = await parse_party_mention_args(context=ctx, args=f"Lucid promote <@{SYSTEM_ID}>")
    assert not sys_promote.success
    assert isinstance(sys_promote.error, PartyError)
    assert sys_promote.error.code is PartyErrorCode.BOT_TARGET
    assert assert_party_error_context(sys_promote.error).is_system is True

    missing_promote = await parse_party_mention_args(context=ctx, args=f"Lucid promote <@{DEPARTED_ID}>")
    assert not missing_promote.success
    assert isinstance(missing_promote.error, PartyError)
    assert missing_promote.error.code is PartyErrorCode.MEMBER_NOT_FOUND

    ok_promote = await parse_party_mention_args(
        context=ctx,
        args=f"Lucid promote <@{TARGET_1_ID}>, <@{TARGET_2_ID}>",
    )
    assert ok_promote.success is True
    assert ok_promote.command == ParsedPartyMentionCommand(
        action="promote",
        alias="lucid",
        targets=(bob, fetched_carol),
    )

    # Demote allows departed uncached users without calling fetch_member or fetch_user.
    ctx.guild.fetch_member.reset_mock()
    ok_demote = await parse_party_mention_args(
        context=ctx,
        args=f"Lucid demote <@{TARGET_1_ID}> <@{DEPARTED_ID}>",
    )
    assert ok_demote.success is True
    assert ok_demote.command == ParsedPartyMentionCommand(
        action="demote",
        alias="lucid",
        target_user_ids=(TARGET_1_ID, DEPARTED_ID),
    )
    ctx.guild.fetch_member.assert_not_awaited()
    ctx.bot.fetch_user.assert_not_awaited()

    bot_demote = await parse_party_mention_args(context=ctx, args=f"Lucid demote <@{BOT_ID}>")
    assert not bot_demote.success
    assert isinstance(bot_demote.error, PartyError)
    assert bot_demote.error.code is PartyErrorCode.BOT_TARGET

    # Remove allows departed uncached users without calling fetch_member or fetch_user.
    ctx.guild.fetch_member.reset_mock()
    departed_remove = await parse_party_mention_args(context=ctx, args=f"Lucid kick <@{DEPARTED_ID}>")
    assert departed_remove.success is True
    assert departed_remove.command == ParsedPartyMentionCommand(
        action="remove",
        alias="lucid",
        target_user_id=DEPARTED_ID,
    )
    ctx.guild.fetch_member.assert_not_awaited()
    ctx.bot.fetch_user.assert_not_awaited()

    bot_remove = await parse_party_mention_args(context=ctx, args=f"Lucid remove <@{BOT_ID}>")
    assert not bot_remove.success
    assert isinstance(bot_remove.error, PartyError)
    assert bot_remove.error.code is PartyErrorCode.BOT_TARGET


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (
            f"move <@{TARGET_1_ID}> Src Dst",
            ParsedPartySyntax(action="move", from_alias="src", to_alias="dst", target_user_ids=(TARGET_1_ID,)),
        ),
        (
            f"MV <@!{TARGET_2_ID}>  Alpha_1   Beta-2  ",
            ParsedPartySyntax(action="move", from_alias="alpha_1", to_alias="beta-2", target_user_ids=(TARGET_2_ID,)),
        ),
    ],
)
def test_parse_party_command_syntax_valid_move(args: str, expected: ParsedPartySyntax):
    assert parse_party_command_syntax(args=args) == expected


@pytest.mark.parametrize(
    ("args", "expected_code"),
    [
        ("move", PartyErrorCode.PARSE_MISSING_TARGETS),
        ("mv   ", PartyErrorCode.PARSE_MISSING_TARGETS),
        ("move Alice src dst", PartyErrorCode.PARSE_MISSING_TARGETS),
        (f"move {TARGET_1_ID} src dst", PartyErrorCode.PARSE_MISSING_TARGETS),
        (f"move <@{TARGET_1_ID}>src dst", PartyErrorCode.PARSE_INVALID_TARGET_USAGE),
        (f"move <@{TARGET_1_ID}>, src dst", PartyErrorCode.PARSE_INVALID_TARGET_USAGE),
        (f"move <@{TARGET_1_ID}> <@{TARGET_2_ID}> src dst", PartyErrorCode.PARSE_MULTIPLE_TARGETS),
        (f"move <@{TARGET_1_ID}><@{TARGET_2_ID}> src dst", PartyErrorCode.PARSE_MULTIPLE_TARGETS),
        (f"move <@{TARGET_1_ID}> <@{TARGET_2_ID}>", PartyErrorCode.PARSE_MULTIPLE_TARGETS),
        (f"move <@{TARGET_1_ID}> <@{TARGET_2_ID}>, src dst", PartyErrorCode.PARSE_MULTIPLE_TARGETS),
        (f"move <@{TARGET_1_ID}> <@{TARGET_2_ID}>, dst", PartyErrorCode.PARSE_MULTIPLE_TARGETS),
        (f"move <@{TARGET_1_ID}> <@{TARGET_2_ID}>src dst", PartyErrorCode.PARSE_MULTIPLE_TARGETS),
        (f"move <@&{ROLE_ID}> src dst", PartyErrorCode.PARSE_ROLE_TARGET),
        (f"move <@{TARGET_1_ID}> <@&{ROLE_ID}> dst", PartyErrorCode.PARSE_ROLE_TARGET),
        ("move @everyone src dst", PartyErrorCode.PARSE_MASS_MENTION_TARGET),
        (f"move <@{TARGET_1_ID}> @here dst", PartyErrorCode.PARSE_MASS_MENTION_TARGET),
        (f"move <@{TARGET_1_ID}>", PartyErrorCode.PARSE_MISSING_ALIAS),
        (f"mv <@{TARGET_1_ID}> src", PartyErrorCode.PARSE_MISSING_ALIAS),
        (f"move <@{TARGET_1_ID}> src dst extra", PartyErrorCode.PARSE_UNEXPECTED_ARGS),
        (f"move <@{TARGET_1_ID}> bad! dst", PartyErrorCode.ALIAS_INVALID_FORMAT),
        (f"move <@{TARGET_1_ID}> src too_long_9", PartyErrorCode.ALIAS_INVALID_FORMAT),
        (f"move <@{TARGET_1_ID}> move dst", PartyErrorCode.ALIAS_RESERVED),
        (f"move <@{TARGET_1_ID}> src mv", PartyErrorCode.ALIAS_RESERVED),
    ],
)
def test_parse_party_command_syntax_rejects_invalid_move(args: str, expected_code: PartyErrorCode):
    with pytest.raises(PartyError) as exc_info:
        parse_party_command_syntax(args=args)
    assert exc_info.value.code is expected_code
    if expected_code.value.startswith("party_parse_"):
        assert assert_party_error_context(exc_info.value).action == "move"


async def test_parse_party_mention_args_resolves_and_validates_move_targets():
    actor = _make_member(user_id=ACTOR_ID, display_name="Alice")
    bob = _make_member(user_id=TARGET_1_ID, display_name="Bob")
    fetched_carol = _make_member(user_id=TARGET_2_ID, display_name="Carol")
    bot_member = _make_member(user_id=BOT_ID, display_name="HelperBot", bot=True)
    system_member = _make_member(user_id=SYSTEM_ID, display_name="Discord", system=True)
    ctx = _make_context(
        actor=actor,
        guild_members=[actor, bob, bot_member, system_member],
        fetched_members={TARGET_2_ID: fetched_carol},
    )

    self_move = await parse_party_mention_args(context=ctx, args=f"mv <@{ACTOR_ID}> Src Dst")
    assert self_move.success is True
    assert self_move.command == ParsedPartyMentionCommand(
        action="move",
        from_alias="src",
        to_alias="dst",
        targets=(actor,),
    )
    ctx.guild.fetch_member.assert_not_awaited()

    fetched_move = await parse_party_mention_args(context=ctx, args=f"move <@!{TARGET_2_ID}> Src Dst")
    assert fetched_move.success is True
    assert fetched_move.command == ParsedPartyMentionCommand(
        action="move",
        from_alias="src",
        to_alias="dst",
        targets=(fetched_carol,),
    )

    missing_move = await parse_party_mention_args(context=ctx, args=f"move <@{DEPARTED_ID}> src dst")
    assert not missing_move.success
    assert isinstance(missing_move.error, PartyError)
    assert missing_move.error.code is PartyErrorCode.MEMBER_NOT_FOUND
    assert assert_party_error_context(missing_move.error).user_id == str(DEPARTED_ID)

    bot_move = await parse_party_mention_args(context=ctx, args=f"move <@{BOT_ID}> src dst")
    assert not bot_move.success
    assert isinstance(bot_move.error, PartyError)
    assert bot_move.error.code is PartyErrorCode.BOT_TARGET
    assert assert_party_error_context(bot_move.error).is_system is False

    sys_move = await parse_party_mention_args(context=ctx, args=f"move <@{SYSTEM_ID}> src dst")
    assert not sys_move.success
    assert isinstance(sys_move.error, PartyError)
    assert sys_move.error.code is PartyErrorCode.BOT_TARGET
    assert assert_party_error_context(sys_move.error).is_system is True


async def test_parse_party_mention_args_handles_availability_and_alias_first_rejection():
    ctx = _make_context()

    now_avail = await parse_party_mention_args(context=ctx, args="Lucid avail")
    assert now_avail.success is True
    assert now_avail.resolved_action == "availability"
    assert now_avail.command == ParsedPartyMentionCommand(
        action="availability",
        alias="lucid",
        raw_when=None,
    )

    when_avail = await parse_party_mention_args(context=ctx, args="Lucid availability tomorrow 6pm")
    assert when_avail.success is True
    assert when_avail.resolved_action == "availability"
    assert when_avail.command == ParsedPartyMentionCommand(
        action="availability",
        alias="lucid",
        raw_when="tomorrow 6pm",
    )

    bad_order = await parse_party_mention_args(context=ctx, args="avail lucid")
    assert bad_order.success is False
    assert bad_order.resolved_action == "availability"
    assert bad_order.error is not None
    assert bad_order.error.code is PartyErrorCode.PARSE_ALIAS_FIRST_USAGE
    assert assert_party_error_context(bad_order.error).token == "avail"
