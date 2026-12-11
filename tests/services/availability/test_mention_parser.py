from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from services.availability import mention_parser
from services.availability.errors import AvailabilityError, AvailabilityErrorCode
from services.errors import CommonErrorCode


def _make_member(*, user_id: int, bot: bool = False, system: bool = False) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = bot
    member.system = system
    return member


def test_parse_availability_command_syntax_routes_and_rejects_invalid() -> None:
    assert mention_parser.parse_availability_command_syntax(args=None).action == "view"
    assert mention_parser.parse_availability_command_syntax(args="   ").action == "view"
    assert mention_parser.parse_availability_command_syntax(args="VIEW").action == "view"
    assert mention_parser.parse_availability_command_syntax(args="VIEW").target_user_id is None
    assert mention_parser.parse_availability_command_syntax(args="HELP").action == "help"

    for raw, expected_action in (
        ("edit", "edit"),
        ("EDIT Mon 6-11pm", "edit"),
        ("special", "special"),
        ("special Dec 18 8-10pm", "special"),
        ("clear", "clear"),
        ("clear all", "clear"),
        ("pause", "pause"),
        ("PAUSE @bob", "pause"),
        ("unpause", "unpause"),
        ("Unpause", "unpause"),
    ):
        parsed = mention_parser.parse_availability_command_syntax(args=raw)
        assert parsed.action == expected_action
        assert parsed.target_user_id is None

    for raw in ("<@123456789012345678>", "view <@!123456789012345678>"):
        parsed = mention_parser.parse_availability_command_syntax(args=raw)
        assert parsed.action == "view"
        assert parsed.target_user_id == 123456789012345678

    with pytest.raises(AvailabilityError) as help_exc:
        mention_parser.parse_availability_command_syntax(args="help extra")
    assert help_exc.value.code is AvailabilityErrorCode.PARSE_UNEXPECTED_ARGS
    assert help_exc.value.context.action == "help"

    for raw_bad, expected_code in (
        ("<@&123456789012345678>", AvailabilityErrorCode.PARSE_ROLE_TARGET),
        ("view <@&123456789012345678>", AvailabilityErrorCode.PARSE_ROLE_TARGET),
        ("@everyone", AvailabilityErrorCode.PARSE_MASS_MENTION_TARGET),
        ("view @here", AvailabilityErrorCode.PARSE_MASS_MENTION_TARGET),
        ("<@123456789012345678> <@223456789012345678>", AvailabilityErrorCode.PARSE_MULTIPLE_TARGETS),
        ("view <@123456789012345678> <@223456789012345678>", AvailabilityErrorCode.PARSE_MULTIPLE_TARGETS),
        ("view someone", AvailabilityErrorCode.PARSE_INVALID_TARGET_USAGE),
        ("view <@123456789012345678> extra", AvailabilityErrorCode.PARSE_INVALID_TARGET_USAGE),
        ("<@123456789012345678> extra", AvailabilityErrorCode.PARSE_INVALID_TARGET_USAGE),
    ):
        with pytest.raises(AvailabilityError) as exc_info:
            mention_parser.parse_availability_command_syntax(args=raw_bad)
        assert exc_info.value.code is expected_code
        assert exc_info.value.context.action == "view"

    with pytest.raises(AvailabilityError) as unknown_exc:
        mention_parser.parse_availability_command_syntax(args="someone")
    assert unknown_exc.value.code is AvailabilityErrorCode.PARSE_UNKNOWN_ACTION
    assert unknown_exc.value.context.action == "someone"
    assert unknown_exc.value.context.token == "someone"


async def test_parse_availability_mention_args_context_and_member_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dm_context = MagicMock()
    dm_context.guild = None
    dm_res = await mention_parser.parse_availability_mention_args(context=dm_context, args=None)
    assert dm_res.success is False
    assert dm_res.error is not None
    assert dm_res.error.code is CommonErrorCode.GUILD_ONLY
    assert dm_res.resolved_action is None

    no_author_context = MagicMock()
    no_author_context.guild = MagicMock()
    no_author_context.author = None
    with pytest.raises(ValueError, match=r"context\.author is required"):
        await mention_parser.parse_availability_mention_args(context=no_author_context, args=None)

    actor = _make_member(user_id=111111111111111111)
    context = MagicMock()
    context.guild = MagicMock()
    context.author = actor
    context.message = None

    for raw_args, expected_action, expected_code in (
        ("help extra", "help", AvailabilityErrorCode.PARSE_UNEXPECTED_ARGS),
        ("view nope", "view", AvailabilityErrorCode.PARSE_INVALID_TARGET_USAGE),
        ("bogus", None, AvailabilityErrorCode.PARSE_UNKNOWN_ACTION),
    ):
        res = await mention_parser.parse_availability_mention_args(context=context, args=raw_args)
        assert res.success is False
        assert res.error is not None
        assert res.error.code is expected_code
        assert res.resolved_action == expected_action

    # Self-mention fast-path via resolve_guild_member_by_id
    context.guild.get_member.return_value = None
    context.guild.fetch_member = AsyncMock()
    self_res = await mention_parser.parse_availability_mention_args(
        context=context,
        args=f"<@{actor.id}>",
    )
    assert self_res.success is True
    assert self_res.command is not None
    assert self_res.command.action == "view"
    assert self_res.command.target_member is actor
    context.guild.fetch_member.assert_not_awaited()

    resolve_mock = AsyncMock()
    monkeypatch.setattr(mention_parser, "resolve_guild_member_by_id", resolve_mock)

    plain_view = await mention_parser.parse_availability_mention_args(context=context, args=None)
    assert plain_view.success is True
    assert plain_view.command is not None
    assert plain_view.command.action == "view"
    assert plain_view.command.target_member is None
    resolve_mock.assert_not_awaited()

    target_member = _make_member(user_id=222222222222222222)
    resolve_mock.return_value = target_member
    other_res = await mention_parser.parse_availability_mention_args(
        context=context,
        args=f"view <@!{target_member.id}>",
    )
    assert other_res.success is True
    assert other_res.command is not None
    assert other_res.command.target_member is target_member
    resolve_mock.assert_awaited_once_with(context=context, user_id=target_member.id)

    resolve_mock.return_value = None
    missing_res = await mention_parser.parse_availability_mention_args(
        context=context,
        args="<@333333333333333333>",
    )
    assert missing_res.success is False
    assert missing_res.resolved_action == "view"
    assert missing_res.error is not None
    assert missing_res.error.code is AvailabilityErrorCode.MEMBER_NOT_FOUND
    assert missing_res.error.context.user_id == "333333333333333333"

    bot_member = _make_member(user_id=444444444444444444, bot=True)
    resolve_mock.return_value = bot_member
    bot_res = await mention_parser.parse_availability_mention_args(
        context=context,
        args=f"<@{bot_member.id}>",
    )
    assert bot_res.success is False
    assert bot_res.resolved_action == "view"
    assert bot_res.error is not None
    assert bot_res.error.code is AvailabilityErrorCode.BOT_TARGET
    assert bot_res.error.context.user_id == str(bot_member.id)
