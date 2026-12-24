from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from data.user_characters.constants import USER_CHARACTER_NAME_MAX_LENGTH
from services.errors import CommonErrorCode
from services.user_characters import parser
from services.user_characters.errors import UserCharactersError, UserCharactersErrorCode


def _make_member(*, user_id: int) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    return member


def test_parse_user_characters_command_syntax_routes_subcommands_and_rejects_invalid() -> None:
    assert parser.parse_user_characters_command_syntax(args=None).action == "help"
    assert parser.parse_user_characters_command_syntax(args="   ").action == "help"
    assert parser.parse_user_characters_command_syntax(args="HELP").action == "help"

    with pytest.raises(UserCharactersError) as help_exc:
        parser.parse_user_characters_command_syntax(args="help extra")
    assert help_exc.value.code is UserCharactersErrorCode.PARSE_UNEXPECTED_ARGS
    assert help_exc.value.context.action == "help"

    add_single = parser.parse_user_characters_command_syntax(args="ADD Hero")
    assert add_single.action == "add"
    assert add_single.character_name == "Hero"

    add_multi = parser.parse_user_characters_command_syntax(args="  add   Dark\t  Knight ")
    assert add_multi.action == "add"
    assert add_multi.character_name == "Dark Knight"

    remove_cmd = parser.parse_user_characters_command_syntax(args="ReMoVe  Ice  Mage ")
    assert remove_cmd.action == "remove"
    assert remove_cmd.character_name == "Ice Mage"

    view_cmd = parser.parse_user_characters_command_syntax(args="VIEW   Asianeu ")
    assert view_cmd.action == "view"
    assert view_cmd.character_name == "Asianeu"

    for missing_view in ("view", "VIEW   "):
        with pytest.raises(UserCharactersError) as view_missing_exc:
            parser.parse_user_characters_command_syntax(args=missing_view)
        assert view_missing_exc.value.code is UserCharactersErrorCode.NAME_MISSING
        assert view_missing_exc.value.context.action == "view"

    for verb in ("add", "remove"):
        with pytest.raises(UserCharactersError) as missing_exc:
            parser.parse_user_characters_command_syntax(args=verb)
        assert missing_exc.value.code is UserCharactersErrorCode.NAME_MISSING
        assert missing_exc.value.context.action == verb

        with pytest.raises(UserCharactersError) as long_exc:
            parser.parse_user_characters_command_syntax(args=f"{verb} {'x' * (USER_CHARACTER_NAME_MAX_LENGTH + 1)}")
        assert long_exc.value.code is UserCharactersErrorCode.NAME_TOO_LONG
        assert long_exc.value.context.action == verb

    list_self = parser.parse_user_characters_command_syntax(args="LIST")
    assert list_self.action == "list"
    assert list_self.target_user_id is None

    list_mention = parser.parse_user_characters_command_syntax(args="list <@123456789012345678>")
    assert list_mention.action == "list"
    assert list_mention.target_user_id == 123456789012345678

    list_nick_mention = parser.parse_user_characters_command_syntax(args="list <@!123456789012345678>")
    assert list_nick_mention.action == "list"
    assert list_nick_mention.target_user_id == 123456789012345678

    bad_list_cases = (
        ("list <@&123456789012345678>", UserCharactersErrorCode.PARSE_ROLE_TARGET),
        ("list @everyone", UserCharactersErrorCode.PARSE_MASS_MENTION_TARGET),
        ("list @here", UserCharactersErrorCode.PARSE_MASS_MENTION_TARGET),
        ("list <@123456789012345678> <@223456789012345678>", UserCharactersErrorCode.PARSE_MULTIPLE_TARGETS),
        ("list someone", UserCharactersErrorCode.PARSE_INVALID_TARGET_USAGE),
        ("list <@123456789012345678> extra", UserCharactersErrorCode.PARSE_INVALID_TARGET_USAGE),
    )
    for raw_args, expected_code in bad_list_cases:
        with pytest.raises(UserCharactersError) as list_exc:
            parser.parse_user_characters_command_syntax(args=raw_args)
        assert list_exc.value.code is expected_code
        assert list_exc.value.context.action == "list"

    with pytest.raises(UserCharactersError) as unknown_exc:
        parser.parse_user_characters_command_syntax(args="rename Hero")
    assert unknown_exc.value.code is UserCharactersErrorCode.PARSE_UNKNOWN_ACTION
    assert unknown_exc.value.context.action == "rename"
    assert unknown_exc.value.context.token == "rename"


async def test_resolve_user_characters_mention_command_context_and_member_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dm_context = MagicMock()
    dm_context.guild = None
    with pytest.raises(UserCharactersError) as dm_exc:
        await parser.resolve_user_characters_mention_command(
            context=dm_context,
            syntax=parser.ParsedUserCharactersSyntax(action="list"),
        )
    assert dm_exc.value.code is CommonErrorCode.GUILD_ONLY

    no_author_context = MagicMock()
    no_author_context.guild = MagicMock()
    no_author_context.author = None
    with pytest.raises(ValueError, match=r"context\.author is required"):
        await parser.resolve_user_characters_mention_command(
            context=no_author_context,
            syntax=parser.ParsedUserCharactersSyntax(action="list"),
        )

    actor = _make_member(user_id=111111111111111111)
    context = MagicMock()
    context.guild = MagicMock()
    context.author = actor

    # Known-action errors preserve resolved action; unknown-action errors clear it
    for raw_args, expected_action, expected_code, expected_admin_err in (
        ("add", "add", UserCharactersErrorCode.NAME_MISSING, False),
        ("remove", "remove", UserCharactersErrorCode.NAME_MISSING, False),
        ("view", "view", UserCharactersErrorCode.NAME_MISSING, False),
        ("list nope", "list", UserCharactersErrorCode.PARSE_INVALID_TARGET_USAGE, False),
        ("help extra", "help", UserCharactersErrorCode.PARSE_UNEXPECTED_ARGS, False),
        ("edit Hero", None, UserCharactersErrorCode.PARSE_UNKNOWN_ACTION, False),
        ("<@555000000000000001> add", "admin_add", UserCharactersErrorCode.NAME_MISSING, True),
        ("<@555000000000000001> list", None, UserCharactersErrorCode.PARSE_ADMIN_USAGE, True),
    ):
        with pytest.raises(UserCharactersError) as exc_info:
            parser.parse_user_characters_command_syntax(args=raw_args, author_id=actor.id)
        assert exc_info.value.code is expected_code
        assert parser.resolve_mention_error_action(error=exc_info.value) == expected_action
        assert parser.is_admin_parse_error(error=exc_info.value) is expected_admin_err

    view_syntax = parser.parse_user_characters_command_syntax(args="view  Asianeu ")
    view_cmd = await parser.resolve_user_characters_mention_command(context=context, syntax=view_syntax)
    assert view_cmd.action == "view"
    assert view_cmd.character_name == "Asianeu"
    assert view_cmd.is_admin_action is False

    # Self-mention fast-path on list returns context.author directly without fetching from guild
    context.guild.get_member.return_value = None
    context.guild.fetch_member = AsyncMock()
    context.message = None
    list_self_syntax = parser.parse_user_characters_command_syntax(args=f"list <@{actor.id}>")
    list_self_cmd = await parser.resolve_user_characters_mention_command(context=context, syntax=list_self_syntax)
    assert list_self_cmd.target_member is actor
    context.guild.fetch_member.assert_not_awaited()

    # list without target returns target_member=None without calling resolve_guild_member_by_id
    resolve_mock = AsyncMock()
    monkeypatch.setattr(parser, "resolve_guild_member_by_id", resolve_mock)

    list_cmd = await parser.resolve_user_characters_mention_command(
        context=context,
        syntax=parser.parse_user_characters_command_syntax(args="list"),
    )
    assert list_cmd.action == "list"
    assert list_cmd.target_member is None
    resolve_mock.assert_not_awaited()

    # Other member resolved via resolve_guild_member_by_id
    target_member = _make_member(user_id=222222222222222222)
    resolve_mock.return_value = target_member
    list_other_cmd = await parser.resolve_user_characters_mention_command(
        context=context,
        syntax=parser.parse_user_characters_command_syntax(args=f"list <@!{target_member.id}>"),
    )
    assert list_other_cmd.target_member is target_member
    resolve_mock.assert_awaited_once_with(context=context, user_id=target_member.id)

    # Missing target member raises MEMBER_NOT_FOUND
    resolve_mock.return_value = None
    with pytest.raises(UserCharactersError) as missing_exc:
        await parser.resolve_user_characters_mention_command(
            context=context,
            syntax=parser.parse_user_characters_command_syntax(args="list <@333333333333333333>"),
        )
    assert missing_exc.value.code is UserCharactersErrorCode.MEMBER_NOT_FOUND
    assert missing_exc.value.context.user_id == "333333333333333333"


def test_parse_admin_target_syntax_routes_add_remove_and_rejects_invalid() -> None:
    assert parser.is_admin_target_syntax(args="<@500000000000000001> add Hero") is True
    assert parser.is_admin_target_syntax(args="<@!500000000000000001> remove Hero") is True
    assert parser.is_admin_target_syntax(args="<@&5> add Hero") is False
    assert parser.is_admin_target_syntax(args="<@foo add Hero") is False
    assert parser.is_admin_target_syntax(args="<@123 add Hero") is False
    assert parser.is_admin_target_syntax(args="add Hero") is False
    assert parser.is_admin_target_syntax(args=None) is False

    add_cmd = parser.parse_user_characters_command_syntax(args="<@500000000000000001>  ADD  Dark   Knight ")
    assert (add_cmd.action, add_cmd.character_name, add_cmd.target_user_id, add_cmd.is_admin_action) == (
        "admin_add",
        "Dark Knight",
        500000000000000001,
        True,
    )
    remove_cmd = parser.parse_user_characters_command_syntax(args="<@!500000000000000001> remove Hero")
    assert (remove_cmd.action, remove_cmd.character_name, remove_cmd.target_user_id, remove_cmd.is_admin_action) == (
        "admin_remove",
        "Hero",
        500000000000000001,
        True,
    )

    for raw, code in (
        ("<@500000000000000001>", UserCharactersErrorCode.PARSE_ADMIN_USAGE),
        ("<@500000000000000001> list", UserCharactersErrorCode.PARSE_ADMIN_USAGE),
        ("<@500000000000000001> view Hero", UserCharactersErrorCode.PARSE_ADMIN_USAGE),
        ("<@500000000000000001> <@600000000000000001> add Hero", UserCharactersErrorCode.PARSE_MULTIPLE_TARGETS),
        ("<@500000000000000001> <@500000000000000001> add Hero", UserCharactersErrorCode.PARSE_MULTIPLE_TARGETS),
    ):
        with pytest.raises(UserCharactersError) as exc:
            parser.parse_user_characters_command_syntax(args=raw)
        assert exc.value.code is code
        assert exc.value.context.action == "admin"

    for verb in ("add", "remove"):
        with pytest.raises(UserCharactersError) as missing:
            parser.parse_user_characters_command_syntax(args=f"<@500000000000000001> {verb}")
        assert missing.value.code is UserCharactersErrorCode.NAME_MISSING
        assert missing.value.context.action == f"admin_{verb}"

    # Self-mention collapses in syntax when author_id matches, including missing-name errors
    self_id = 500000000000000001
    self_add = parser.parse_user_characters_command_syntax(args=f"<@{self_id}> add Hero", author_id=self_id)
    assert (self_add.action, self_add.character_name, self_add.target_user_id, self_add.is_admin_action) == (
        "add",
        "Hero",
        None,
        False,
    )
    with pytest.raises(UserCharactersError) as self_missing:
        parser.parse_user_characters_command_syntax(args=f"<@{self_id}> add", author_id=self_id)
    assert self_missing.value.code is UserCharactersErrorCode.NAME_MISSING
    assert self_missing.value.context.action == "add"
    assert parser.is_admin_parse_error(error=self_missing.value) is False

    # Multi-target / bad subcommand with self still raises admin parse error
    for self_admin_err in (
        f"<@{self_id}> <@600000000000000001> add Hero",
        f"<@{self_id}> list",
    ):
        with pytest.raises(UserCharactersError) as exc:
            parser.parse_user_characters_command_syntax(args=self_admin_err, author_id=self_id)
        assert parser.is_admin_parse_error(error=exc.value) is True

    # Role mention or malformed mention as first token is not admin syntax and stays an unknown action
    for non_admin_raw in ("<@&5> add Hero", "<@foo add Hero", "<@123 add Hero"):
        with pytest.raises(UserCharactersError) as non_admin_exc:
            parser.parse_user_characters_command_syntax(args=non_admin_raw)
        assert non_admin_exc.value.code is UserCharactersErrorCode.PARSE_UNKNOWN_ACTION


async def test_resolve_admin_target_mention_command_member_bot_and_self(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = _make_member(user_id=111000000000000001)
    context = MagicMock()
    context.guild = MagicMock()
    context.author = actor

    target = _make_member(user_id=555000000000000001)
    target.bot = False
    target.system = False
    resolve_mock = AsyncMock(return_value=target)
    monkeypatch.setattr(parser, "resolve_guild_member_by_id", resolve_mock)

    syntax_ok = parser.parse_user_characters_command_syntax(args="<@555000000000000001> add Hero")
    ok = await parser.resolve_user_characters_mention_command(context=context, syntax=syntax_ok)
    assert ok.is_admin_action is True
    assert (ok.action, ok.character_name, ok.target_member) == ("admin_add", "Hero", target)
    resolve_mock.assert_awaited_once_with(context=context, user_id=555000000000000001)

    # Member not found raises MEMBER_NOT_FOUND
    resolve_mock.return_value = None
    syntax_missing = parser.parse_user_characters_command_syntax(args="<@555000000000000001> remove Hero")
    with pytest.raises(UserCharactersError) as missing:
        await parser.resolve_user_characters_mention_command(context=context, syntax=syntax_missing)
    assert missing.value.code is UserCharactersErrorCode.MEMBER_NOT_FOUND

    # Bot / system targets raise BOT_TARGET
    for flags in ({"bot": True, "system": False}, {"bot": False, "system": True}):
        bot_target = _make_member(user_id=556000000000000001)
        bot_target.bot = flags["bot"]
        bot_target.system = flags["system"]
        resolve_mock.return_value = bot_target
        with pytest.raises(UserCharactersError) as bot_exc:
            await parser.resolve_user_characters_mention_command(
                context=context,
                syntax=parser.parse_user_characters_command_syntax(args="<@556000000000000001> add Hero"),
            )
        assert bot_exc.value.code is UserCharactersErrorCode.BOT_TARGET

    # Self target collapses without calling resolve_guild_member_by_id even when syntax was parsed without author_id
    resolve_mock.reset_mock()
    self_syntax = parser.parse_user_characters_command_syntax(args="<@111000000000000001> remove Hero")
    self_cmd = await parser.resolve_user_characters_mention_command(context=context, syntax=self_syntax)
    assert self_cmd.is_admin_action is False
    assert (self_cmd.action, self_cmd.character_name, self_cmd.target_member) == ("remove", "Hero", None)
    resolve_mock.assert_not_awaited()


def test_parse_who_subcommand_and_error_action() -> None:
    single = parser.parse_user_characters_command_syntax(args="who Hero")
    assert single == parser.ParsedUserCharactersSyntax(action="who", character_name="Hero")

    multi = parser.parse_user_characters_command_syntax(args="WHO   Multi  Word Name  ")
    assert multi == parser.ParsedUserCharactersSyntax(action="who", character_name="Multi Word Name")

    with pytest.raises(UserCharactersError) as missing_exc:
        parser.parse_user_characters_command_syntax(args="who   ")
    assert missing_exc.value.code is UserCharactersErrorCode.NAME_MISSING
    assert missing_exc.value.context.action == "who"
    assert parser.resolve_mention_error_action(error=missing_exc.value) == "who"

    with pytest.raises(UserCharactersError) as long_exc:
        parser.parse_user_characters_command_syntax(args=f"who {'x' * 26}")
    assert long_exc.value.code is UserCharactersErrorCode.NAME_TOO_LONG
    assert parser.resolve_mention_error_action(error=long_exc.value) == "who"

    with pytest.raises(UserCharactersError) as admin_who_exc:
        parser.parse_user_characters_command_syntax(args="<@500000000000000001> who Hero")
    assert admin_who_exc.value.code is UserCharactersErrorCode.PARSE_ADMIN_USAGE
    assert admin_who_exc.value.context.action == "admin"
