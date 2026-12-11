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


async def test_parse_user_characters_mention_args_context_and_member_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dm_context = MagicMock()
    dm_context.guild = None
    dm_result = await parser.parse_user_characters_mention_args(context=dm_context, args="list")
    assert dm_result.success is False
    assert dm_result.error is not None
    assert dm_result.error.code is CommonErrorCode.GUILD_ONLY
    assert dm_result.resolved_action is None

    no_author_context = MagicMock()
    no_author_context.guild = MagicMock()
    no_author_context.author = None
    with pytest.raises(ValueError, match=r"context\.author is required"):
        await parser.parse_user_characters_mention_args(context=no_author_context, args="list")

    actor = _make_member(user_id=111111111111111111)
    context = MagicMock()
    context.guild = MagicMock()
    context.author = actor

    # Known-action errors preserve resolved_action; unknown-action errors clear it
    for raw_args, expected_action, expected_code in (
        ("add", "add", UserCharactersErrorCode.NAME_MISSING),
        ("remove", "remove", UserCharactersErrorCode.NAME_MISSING),
        ("view", "view", UserCharactersErrorCode.NAME_MISSING),
        ("list nope", "list", UserCharactersErrorCode.PARSE_INVALID_TARGET_USAGE),
        ("help extra", "help", UserCharactersErrorCode.PARSE_UNEXPECTED_ARGS),
        ("edit Hero", None, UserCharactersErrorCode.PARSE_UNKNOWN_ACTION),
    ):
        res = await parser.parse_user_characters_mention_args(context=context, args=raw_args)
        assert res.success is False
        assert res.error is not None
        assert res.error.code is expected_code
        assert res.resolved_action == expected_action

    view_ok = await parser.parse_user_characters_mention_args(context=context, args="view  Asianeu ")
    assert view_ok.success is True
    assert view_ok.command is not None
    assert view_ok.command.action == "view"
    assert view_ok.command.character_name == "Asianeu"
    assert view_ok.resolved_action == "view"

    # Self-mention fast-path returns context.author directly without fetching from guild
    context.guild.get_member.return_value = None
    context.guild.fetch_member = AsyncMock()
    context.message = None
    list_self_mention = await parser.parse_user_characters_mention_args(
        context=context,
        args=f"list <@{actor.id}>",
    )
    assert list_self_mention.success is True
    assert list_self_mention.command is not None
    assert list_self_mention.command.target_member is actor
    context.guild.fetch_member.assert_not_awaited()

    # list without target returns target_member=None without calling resolve_guild_member_by_id
    resolve_mock = AsyncMock()
    monkeypatch.setattr(parser, "resolve_guild_member_by_id", resolve_mock)

    list_self = await parser.parse_user_characters_mention_args(context=context, args="list")
    assert list_self.success is True
    assert list_self.command is not None
    assert list_self.command.action == "list"
    assert list_self.command.target_member is None
    assert list_self.resolved_action == "list"
    resolve_mock.assert_not_awaited()

    # Other member resolved via resolve_guild_member_by_id
    target_member = _make_member(user_id=222222222222222222)
    resolve_mock.return_value = target_member
    list_other = await parser.parse_user_characters_mention_args(
        context=context,
        args=f"list <@!{target_member.id}>",
    )
    assert list_other.success is True
    assert list_other.command is not None
    assert list_other.command.target_member is target_member
    resolve_mock.assert_awaited_once_with(context=context, user_id=target_member.id)

    # Missing target member maps to MEMBER_NOT_FOUND
    resolve_mock.return_value = None
    missing_member = await parser.parse_user_characters_mention_args(
        context=context,
        args="list <@333333333333333333>",
    )
    assert missing_member.success is False
    assert missing_member.resolved_action == "list"
    assert missing_member.error is not None
    assert missing_member.error.code is UserCharactersErrorCode.MEMBER_NOT_FOUND
    assert missing_member.error.context.user_id == "333333333333333333"


def test_parse_admin_target_syntax_routes_add_remove_and_rejects_invalid() -> None:
    assert parser.is_admin_target_syntax(args="<@500000000000000001> add Hero") is True
    assert parser.is_admin_target_syntax(args="<@!500000000000000001> remove Hero") is True
    assert parser.is_admin_target_syntax(args="<@&5> add Hero") is False
    assert parser.is_admin_target_syntax(args="add Hero") is False
    assert parser.is_admin_target_syntax(args=None) is False

    add_cmd = parser.parse_user_characters_command_syntax(args="<@500000000000000001>  ADD  Dark   Knight ")
    assert (add_cmd.action, add_cmd.character_name, add_cmd.target_user_id) == (
        "admin_add",
        "Dark Knight",
        500000000000000001,
    )
    remove_cmd = parser.parse_user_characters_command_syntax(args="<@!500000000000000001> remove Hero")
    assert (remove_cmd.action, remove_cmd.character_name, remove_cmd.target_user_id) == (
        "admin_remove",
        "Hero",
        500000000000000001,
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

    # Role mention as first token is not admin syntax and stays an unknown action
    with pytest.raises(UserCharactersError) as role:
        parser.parse_user_characters_command_syntax(args="<@&5> add Hero")
    assert role.value.code is UserCharactersErrorCode.PARSE_UNKNOWN_ACTION


async def test_parse_admin_target_mention_args_resolves_member_bot_and_self(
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

    ok = await parser.parse_user_characters_mention_args(context=context, args="<@555000000000000001> add Hero")
    assert ok.success is True
    assert ok.is_admin is True
    assert ok.command is not None
    assert (ok.command.action, ok.command.character_name, ok.command.target_member) == ("admin_add", "Hero", target)
    resolve_mock.assert_awaited_once_with(context=context, user_id=555000000000000001)

    # Parse errors still flag admin syntax so handlers can authorize first
    bad = await parser.parse_user_characters_mention_args(context=context, args="<@555000000000000001> add")
    assert bad.success is False
    assert bad.is_admin is True
    assert bad.resolved_action == "admin_add"

    # Member not found
    resolve_mock.return_value = None
    missing = await parser.parse_user_characters_mention_args(context=context, args="<@555000000000000001> remove Hero")
    assert missing.error is not None
    assert missing.error.code is UserCharactersErrorCode.MEMBER_NOT_FOUND
    assert missing.is_admin is True

    # Bot / system targets
    for flags in ({"bot": True, "system": False}, {"bot": False, "system": True}):
        bot_target = _make_member(user_id=556000000000000001)
        bot_target.bot = flags["bot"]
        bot_target.system = flags["system"]
        resolve_mock.return_value = bot_target
        res = await parser.parse_user_characters_mention_args(context=context, args="<@556000000000000001> add Hero")
        assert res.error is not None
        assert res.error.code is UserCharactersErrorCode.TARGET_BOT
        assert res.is_admin is True

    # Self target collapses to the normal self command with no admin flag
    resolve_mock.return_value = actor
    actor.bot = False
    actor.system = False
    selfie = await parser.parse_user_characters_mention_args(context=context, args="<@111000000000000001> remove Hero")
    assert selfie.success is True
    assert selfie.is_admin is False
    assert selfie.command is not None
    assert (selfie.command.action, selfie.command.character_name, selfie.command.target_member) == (
        "remove",
        "Hero",
        None,
    )

    # Non-admin syntax is never flagged
    plain = await parser.parse_user_characters_mention_args(context=context, args="add Hero")
    assert plain.is_admin is False
