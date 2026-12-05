from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ext import commands

from db.constants import PARTY_MAX_LEADERS, PARTY_MAX_MEMBERS, PARTY_RESERVED_ALIASES
from services.party.errors import (
    InvalidPartyAliasError,
    InvalidPartyAnnouncementError,
    PartyBotTargetError,
    PartyGuildOnlyError,
    PartyMemberNotFoundError,
    PartyParseError,
)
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
    assert PartyMentionParseResult(command=cmd, error=PartyGuildOnlyError()).success is False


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
        ("lucid EDIT", ParsedPartySyntax(action="edit", alias="lucid")),
        ("lucid delete", ParsedPartySyntax(action="delete", alias="lucid")),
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
        (
            "lucid announce   Hello raiders!\nBring potions  ",
            ParsedPartySyntax(action="announce", alias="lucid", raw_announcement="Hello raiders!\nBring potions  "),
        ),
    ],
)
def test_parse_party_command_syntax_valid_routing(args: str | None, expected: ParsedPartySyntax):
    assert parse_party_command_syntax(args=args) == expected


@pytest.mark.parametrize(
    ("args", "expected_reason", "expected_action"),
    [
        ("view", "missing_alias", "view"),
        ("join", "missing_alias", "join"),
        ("leave", "missing_alias", "leave"),
        ("help extra", "unexpected_args", "help"),
        ("create my party", "unexpected_args", "create"),
        ("list all", "unexpected_args", "list"),
        ("join lucid extra", "unexpected_args", "join"),
        ("leave lucid extra", "unexpected_args", "leave"),
        ("view lucid extra", "unexpected_args", "view"),
        ("lucid view extra", "unexpected_args", "view"),
        ("lucid join extra", "unexpected_args", "join"),
        ("lucid leave extra", "unexpected_args", "leave"),
        ("lucid self extra", "unexpected_args", "self"),
        ("lucid edit extra", "unexpected_args", "edit"),
        ("lucid delete extra", "unexpected_args", "delete"),
        ("self", "alias_first_usage", "self"),
        ("add @user", "alias_first_usage", "add"),
        ("remove @user", "alias_first_usage", "remove"),
        ("kick @user", "alias_first_usage", "remove"),
        ("edit lucid", "alias_first_usage", "edit"),
        ("promote @user", "alias_first_usage", "promote"),
        ("demote @user", "alias_first_usage", "demote"),
        ("delete lucid", "alias_first_usage", "delete"),
        ("announce hi", "alias_first_usage", "announce"),
        ("lucid unknown", "unknown_action", "unknown"),
        ("lucid announce   \n\t ", "missing_announcement", "announce"),
    ],
)
def test_parse_party_command_syntax_rejects_invalid_routing(
    args: str,
    expected_reason: str,
    expected_action: str,
):
    with pytest.raises(PartyParseError) as exc_info:
        parse_party_command_syntax(args=args)
    assert exc_info.value.reason == expected_reason
    assert exc_info.value.action == expected_action


def test_parse_party_command_syntax_rejects_reserved_and_invalid_aliases():
    for reserved in PARTY_RESERVED_ALIASES:
        with pytest.raises(InvalidPartyAliasError) as exc_info:
            parse_party_command_syntax(args=f"join {reserved}")
        assert exc_info.value.reason == "reserved"

    for bad_alias in ("too_long_9", "bad!alias", f"<@{TARGET_1_ID}>"):
        with pytest.raises(InvalidPartyAliasError) as exc_info:
            parse_party_command_syntax(args=bad_alias)
        assert exc_info.value.reason == "invalid_format"


@pytest.mark.parametrize(
    ("args", "expected_reason"),
    [
        (None, "missing_targets"),
        ("", "missing_targets"),
        ("   ", "missing_targets"),
        ("Alice", "missing_targets"),
        (str(TARGET_1_ID), "missing_targets"),
        ("<@12345>", "missing_targets"),
        (f", <@{TARGET_1_ID}>", "missing_targets"),
        (f"<@&{ROLE_ID}>", "role_target"),
        (f"<@{TARGET_1_ID}> <@&{ROLE_ID}>", "role_target"),
        ("@everyone", "mass_mention_target"),
        (f"<@{TARGET_1_ID}>, @here", "mass_mention_target"),
        (f"<@{TARGET_1_ID}> extra", "invalid_target_usage"),
        (f"<@{TARGET_1_ID}>,", "invalid_target_usage"),
        (f"<@{TARGET_1_ID}>, <@{TARGET_2_ID}>,", "invalid_target_usage"),
        (f"<@{TARGET_1_ID}>,, <@{TARGET_2_ID}>", "invalid_target_usage"),
    ],
)
def test_extract_party_add_target_ids_rejects_invalid_mentions(args: str | None, expected_reason: str):
    with pytest.raises(PartyParseError) as exc_info:
        extract_party_add_target_ids(args=args, alias="boss")
    assert exc_info.value.reason == expected_reason
    assert exc_info.value.action == "add"


def test_extract_party_add_target_ids_enforces_max_members():
    base = 700000000000000000
    too_many = " ".join(f"<@{base + i}>" for i in range(PARTY_MAX_MEMBERS + 1))
    with pytest.raises(PartyParseError) as exc_info:
        extract_party_add_target_ids(args=too_many, alias="boss")
    assert exc_info.value.reason == "too_many_targets"
    assert exc_info.value.max_targets == PARTY_MAX_MEMBERS


@pytest.mark.parametrize("action", ["promote", "demote"])
def test_extract_party_leader_target_ids_enforces_max_leaders(action: str):
    base = 700000000000000000
    too_many = " ".join(f"<@{base + i}>" for i in range(PARTY_MAX_LEADERS + 1))
    with pytest.raises(PartyParseError) as exc_info:
        extract_party_target_ids(
            args=too_many,
            action=action,  # type: ignore[arg-type]
            alias="boss",
            max_targets=PARTY_MAX_LEADERS,
        )
    assert exc_info.value.reason == "too_many_targets"
    assert exc_info.value.action == action
    assert exc_info.value.max_targets == PARTY_MAX_LEADERS


@pytest.mark.parametrize("action", ["remove"])
@pytest.mark.parametrize(
    ("args", "expected_reason"),
    [
        (None, "missing_targets"),
        ("", "missing_targets"),
        ("Bob", "missing_targets"),
        (str(TARGET_1_ID), "missing_targets"),
        ("<@12345>", "missing_targets"),
        (f"<@&{ROLE_ID}>", "role_target"),
        ("@everyone", "mass_mention_target"),
        ("@here", "mass_mention_target"),
        (f"<@{TARGET_1_ID}> <@{TARGET_2_ID}>", "multiple_targets"),
        (f"<@{TARGET_1_ID}><@{TARGET_2_ID}>", "multiple_targets"),
        (f"<@{TARGET_1_ID}>, <@{TARGET_1_ID}>", "multiple_targets"),
        (f"<@{TARGET_1_ID}> <@&{ROLE_ID}>", "role_target"),
        (f"<@{TARGET_1_ID}> @everyone", "mass_mention_target"),
        (f"<@{TARGET_1_ID}> extra", "invalid_target_usage"),
        (f"<@{TARGET_1_ID}>,", "invalid_target_usage"),
    ],
)
def test_extract_single_party_target_id_rejects_invalid_mentions(
    action: str,
    args: str | None,
    expected_reason: str,
):
    with pytest.raises(PartyParseError) as exc_info:
        extract_single_party_target_id(args=args, action=action, alias="boss")  # type: ignore[arg-type]
    assert exc_info.value.reason == expected_reason
    assert exc_info.value.action == action


async def test_parse_party_mention_args_guards_dm_and_author():
    dm_ctx = _make_context(in_dm=True)
    dm_res = await parse_party_mention_args(context=dm_ctx, args="list")
    assert not dm_res.success
    assert isinstance(dm_res.error, PartyGuildOnlyError)

    no_author_ctx = _make_context()
    no_author_ctx.author = None
    with pytest.raises(ValueError, match=r"context\.author is required"):
        await parse_party_mention_args(context=no_author_ctx, args="list")


async def test_parse_party_mention_args_resolves_add_promote_demote_remove_and_announce():
    actor = _make_member(user_id=ACTOR_ID, display_name="Alice")
    bob = _make_member(user_id=TARGET_1_ID, display_name="Bob")
    fetched_carol = _make_member(user_id=TARGET_2_ID, display_name="Carol")
    bot_member = _make_member(user_id=BOT_ID, display_name="HelperBot", bot=True)
    system_member = _make_member(user_id=SYSTEM_ID, display_name="System", system=True)
    raiders_role = _make_role(role_id=ROLE_ID, name="Raiders")

    ctx = _make_context(
        actor=actor,
        guild_members=[bob],
        message_mentions=[bot_member, system_member],
        fetched_members={TARGET_2_ID: fetched_carol},
        roles=[raiders_role],
    )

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
    assert isinstance(missing_add.error, PartyMemberNotFoundError)
    assert missing_add.error.user_id == DEPARTED_ID

    bot_add = await parse_party_mention_args(context=ctx, args=f"Lucid add <@{BOT_ID}>")
    assert not bot_add.success
    assert isinstance(bot_add.error, PartyBotTargetError)
    assert bot_add.error.is_system is False

    sys_promote = await parse_party_mention_args(context=ctx, args=f"Lucid promote <@{SYSTEM_ID}>")
    assert not sys_promote.success
    assert isinstance(sys_promote.error, PartyBotTargetError)
    assert sys_promote.error.is_system is True

    missing_promote = await parse_party_mention_args(context=ctx, args=f"Lucid promote <@{DEPARTED_ID}>")
    assert not missing_promote.success
    assert isinstance(missing_promote.error, PartyMemberNotFoundError)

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
    assert isinstance(bot_demote.error, PartyBotTargetError)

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
    assert isinstance(bot_remove.error, PartyBotTargetError)

    announce_res = await parse_party_mention_args(
        context=ctx,
        args=f"Lucid announce Hey <@&{ROLE_ID}> @everyone!",
    )
    assert announce_res.success is True
    assert announce_res.command == ParsedPartyMentionCommand(
        action="announce",
        alias="lucid",
        announcement="Hey @Raiders @\u200beveryone!",
    )

    invisible_announce = await parse_party_mention_args(context=ctx, args="Lucid announce \u200b")
    assert not invisible_announce.success
    assert isinstance(invisible_announce.error, InvalidPartyAnnouncementError)
    assert invisible_announce.error.reason == "missing"
