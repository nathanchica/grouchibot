from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from domain.errors import CommonErrorCode
from domain.user_characters.errors import UserCharactersError, UserCharactersErrorCode
from domain.user_characters.parser import (
    ParsedUserCharactersSyntax,
    parse_user_characters_command_syntax,
)
from services.user_characters import parser


def _make_member(*, user_id: int) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    return member


async def test_resolve_user_characters_mention_command_context_and_member_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dm_context = MagicMock()
    dm_context.guild = None
    with pytest.raises(UserCharactersError) as dm_exc:
        await parser.resolve_user_characters_mention_command(
            context=dm_context,
            syntax=ParsedUserCharactersSyntax(action="list"),
        )
    assert dm_exc.value.code is CommonErrorCode.GUILD_ONLY

    no_author_context = MagicMock()
    no_author_context.guild = MagicMock()
    no_author_context.author = None
    with pytest.raises(ValueError, match=r"context\.author is required"):
        await parser.resolve_user_characters_mention_command(
            context=no_author_context,
            syntax=ParsedUserCharactersSyntax(action="list"),
        )

    actor = _make_member(user_id=111111111111111111)
    context = MagicMock()
    context.guild = MagicMock()
    context.author = actor

    view_syntax = parse_user_characters_command_syntax(args="view  Asianeu ")
    view_cmd = await parser.resolve_user_characters_mention_command(context=context, syntax=view_syntax)
    assert view_cmd.action == "view"
    assert view_cmd.character_name == "Asianeu"
    assert view_cmd.is_admin_action is False

    # Self-mention fast-path on list returns context.author directly without fetching from guild.
    context.guild.get_member.return_value = None
    context.guild.fetch_member = AsyncMock()
    context.message = None
    list_self_syntax = parse_user_characters_command_syntax(args=f"list <@{actor.id}>")
    list_self_cmd = await parser.resolve_user_characters_mention_command(context=context, syntax=list_self_syntax)
    assert list_self_cmd.target_member is actor
    context.guild.fetch_member.assert_not_awaited()

    # list without target returns target_member=None without calling resolve_guild_member_by_id.
    resolve_mock = AsyncMock()
    monkeypatch.setattr(parser, "resolve_guild_member_by_id", resolve_mock)

    list_cmd = await parser.resolve_user_characters_mention_command(
        context=context,
        syntax=parse_user_characters_command_syntax(args="list"),
    )
    assert list_cmd.action == "list"
    assert list_cmd.target_member is None
    resolve_mock.assert_not_awaited()

    # Other member resolved via resolve_guild_member_by_id.
    target_member = _make_member(user_id=222222222222222222)
    resolve_mock.return_value = target_member
    list_other_cmd = await parser.resolve_user_characters_mention_command(
        context=context,
        syntax=parse_user_characters_command_syntax(args=f"list <@!{target_member.id}>"),
    )
    assert list_other_cmd.target_member is target_member
    resolve_mock.assert_awaited_once_with(context=context, user_id=target_member.id)

    # Missing target member raises MEMBER_NOT_FOUND.
    resolve_mock.return_value = None
    with pytest.raises(UserCharactersError) as missing_exc:
        await parser.resolve_user_characters_mention_command(
            context=context,
            syntax=parse_user_characters_command_syntax(args="list <@333333333333333333>"),
        )
    assert missing_exc.value.code is UserCharactersErrorCode.MEMBER_NOT_FOUND
    assert missing_exc.value.context.user_id == "333333333333333333"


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

    syntax_ok = parse_user_characters_command_syntax(args="<@555000000000000001> add Hero")
    ok = await parser.resolve_user_characters_mention_command(context=context, syntax=syntax_ok)
    assert ok.is_admin_action is True
    assert (ok.action, ok.character_name, ok.target_member) == ("admin_add", "Hero", target)
    resolve_mock.assert_awaited_once_with(context=context, user_id=555000000000000001)

    resolve_mock.return_value = None
    syntax_missing = parse_user_characters_command_syntax(args="<@555000000000000001> remove Hero")
    with pytest.raises(UserCharactersError) as missing:
        await parser.resolve_user_characters_mention_command(context=context, syntax=syntax_missing)
    assert missing.value.code is UserCharactersErrorCode.MEMBER_NOT_FOUND

    for flags in ({"bot": True, "system": False}, {"bot": False, "system": True}):
        bot_target = _make_member(user_id=556000000000000001)
        bot_target.bot = flags["bot"]
        bot_target.system = flags["system"]
        resolve_mock.return_value = bot_target
        with pytest.raises(UserCharactersError) as bot_exc:
            await parser.resolve_user_characters_mention_command(
                context=context,
                syntax=parse_user_characters_command_syntax(args="<@556000000000000001> add Hero"),
            )
        assert bot_exc.value.code is UserCharactersErrorCode.BOT_TARGET

    # Self target collapses without calling resolve_guild_member_by_id even when syntax was parsed without author_id.
    resolve_mock.reset_mock()
    self_syntax = parse_user_characters_command_syntax(args="<@111000000000000001> remove Hero")
    self_cmd = await parser.resolve_user_characters_mention_command(context=context, syntax=self_syntax)
    assert self_cmd.is_admin_action is False
    assert (self_cmd.action, self_cmd.character_name, self_cmd.target_member) == ("remove", "Hero", None)
    resolve_mock.assert_not_awaited()
