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
