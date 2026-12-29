from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord import app_commands
from discord.ext import commands

from cogs.fame import FameCog, setup
from command_docs.fame import DEFAME_COMMAND_DOCS, FAME_COMMAND_DOCS
from handlers.fame.reactions import FameMessageEditDebouncer
from services.fame.common import (
    MENTION_DROP_FAME,
    MENTION_RAISE_FAME,
    SLASH_DROP_FAME,
    SLASH_RAISE_FAME,
    FameActionSpec,
)
from tests.cogs.helpers import invoke_cog_command
from utils.lock import KeyedAsyncLock


def _make_bot() -> MagicMock:
    return MagicMock(spec=commands.Bot)


async def test_setup_registers_fame_cog_commands_and_debouncer():
    bot = commands.Bot(command_prefix=commands.when_mentioned, intents=discord.Intents.none(), help_command=None)

    await setup(bot)

    cog = bot.get_cog("FameCog")
    assert isinstance(cog, FameCog)
    assert cog.bot is bot
    assert isinstance(cog._mention_locks, KeyedAsyncLock)
    assert isinstance(cog._message_locks, KeyedAsyncLock)
    assert isinstance(cog._edit_debouncer, FameMessageEditDebouncer)

    # Slash group & subcommands
    slash_group = bot.tree.get_command("fame")
    assert isinstance(slash_group, app_commands.Group)
    assert slash_group.description == "Check, adjust, and rank server fame"
    assert slash_group.guild_only is True
    assert {cmd.name for cmd in slash_group.commands} == {"raise", "drop", "set", "check", "board"}

    for subcommand_name in ("raise", "drop"):
        subcommand = slash_group.get_command(subcommand_name)
        assert isinstance(subcommand, app_commands.Command)
        assert [(param.name, param.required) for param in subcommand.parameters] == [("user", True)]

    set_slash = slash_group.get_command("set")
    assert isinstance(set_slash, app_commands.Command)
    assert [(param.name, param.required) for param in set_slash.parameters] == [("user", True), ("value", True)]

    check_slash = slash_group.get_command("check")
    assert isinstance(check_slash, app_commands.Command)
    assert [(param.name, param.required) for param in check_slash.parameters] == [("user", False)]

    board_slash = slash_group.get_command("board")
    assert isinstance(board_slash, app_commands.Command)
    assert board_slash.parameters == []

    # Prefix groups & subcommands
    fame_cmd = bot.get_command("fame")
    assert isinstance(fame_cmd, commands.Group)
    assert fame_cmd.invoke_without_command is True
    assert fame_cmd.case_insensitive is True
    assert {cmd.name for cmd in fame_cmd.commands} == {"check", "board"}

    defame_cmd = bot.get_command("defame")
    assert isinstance(defame_cmd, commands.Group)
    assert defame_cmd.invoke_without_command is True
    assert defame_cmd.case_insensitive is True
    assert defame_cmd.commands == set()

    # Listeners
    assert ("on_raw_reaction_add", "on_raw_reaction_add") in cog.__cog_listeners__


async def test_cog_unload_closes_edit_debouncer():
    bot = _make_bot()
    cog = FameCog(bot)

    with patch.object(cog._edit_debouncer, "aclose", new=AsyncMock()) as mock_aclose:
        await cog.cog_unload()

    mock_aclose.assert_awaited_once_with()


@pytest.mark.parametrize(
    ("method_name", "expected_spec"),
    [
        ("raise_fame", SLASH_RAISE_FAME),
        ("drop_fame", SLASH_DROP_FAME),
    ],
)
async def test_slash_adjust_fame_commands_delegate_to_handler(
    method_name: str,
    expected_spec: FameActionSpec,
):
    bot = _make_bot()
    cog = FameCog(bot)
    interaction = MagicMock(spec=discord.Interaction)
    target = MagicMock(spec=discord.Member)

    with patch("cogs.fame.handle_slash_adjust_fame", new=AsyncMock()) as mock_handler:
        await invoke_cog_command(getattr(cog, method_name), cog, interaction, target)

    mock_handler.assert_awaited_once_with(
        interaction=interaction,
        user=target,
        spec=expected_spec,
    )


async def test_slash_set_fame_delegates_to_handler():
    bot = _make_bot()
    cog = FameCog(bot)
    interaction = MagicMock(spec=discord.Interaction)
    target = MagicMock(spec=discord.Member)

    with patch("cogs.fame.handle_slash_set_fame", new=AsyncMock()) as mock_handler:
        await invoke_cog_command(cog.set_fame, cog, interaction, user=target, value=42)

    mock_handler.assert_awaited_once_with(
        interaction=interaction,
        user=target,
        value=42,
    )


@pytest.mark.parametrize("use_default", [True, False])
async def test_slash_check_fame_delegates_to_handler(use_default: bool):
    bot = _make_bot()
    cog = FameCog(bot)
    interaction = MagicMock(spec=discord.Interaction)
    target = None if use_default else MagicMock(spec=discord.Member)

    with patch("cogs.fame.handle_slash_check_fame", new=AsyncMock()) as mock_handler:
        if use_default:
            await invoke_cog_command(cog.check_fame, cog, interaction)
        else:
            await invoke_cog_command(cog.check_fame, cog, interaction, target)

    mock_handler.assert_awaited_once_with(
        interaction=interaction,
        user=target,
    )


async def test_slash_board_delegates_to_handler():
    bot = _make_bot()
    cog = FameCog(bot)
    interaction = MagicMock(spec=discord.Interaction)

    with patch("cogs.fame.handle_slash_fame_board", new=AsyncMock()) as mock_handler:
        await invoke_cog_command(cog.board, cog, interaction)

    mock_handler.assert_awaited_once_with(
        interaction=interaction,
    )


@pytest.mark.parametrize(
    (
        "method_name",
        "args",
        "expected_spec",
        "expected_doc",
        "expected_path",
    ),
    [
        ("fame_group", None, MENTION_RAISE_FAME, FAME_COMMAND_DOCS, "fame"),
        ("fame_group", "<@123> gg", MENTION_RAISE_FAME, FAME_COMMAND_DOCS, "fame"),
        ("defame_group", None, MENTION_DROP_FAME, DEFAME_COMMAND_DOCS, "defame"),
        ("defame_group", "<@123> boo", MENTION_DROP_FAME, DEFAME_COMMAND_DOCS, "defame"),
    ],
)
async def test_mention_fame_groups_delegate_to_handler(
    method_name: str,
    args: str | None,
    expected_spec: FameActionSpec,
    expected_doc: object,
    expected_path: str,
):
    bot = _make_bot()
    cog = FameCog(bot)
    context = MagicMock(spec=commands.Context)

    with patch("cogs.fame.handle_mention_fame", new=AsyncMock()) as mock_handler:
        kwargs = {} if args is None else {"args": args}
        await invoke_cog_command(getattr(cog, method_name), cog, context, **kwargs)

    mock_handler.assert_awaited_once_with(
        bot=bot,
        mention_locks=cog._mention_locks,
        context=context,
        args=args,
        spec=expected_spec,
        doc=expected_doc,
        command_path=expected_path,
        message_locks=cog._message_locks,
    )


@pytest.mark.parametrize(
    ("method_name", "handler_attr", "param_name", "value", "uses_bot"),
    [
        ("check_fame_mention", "handle_mention_fame_check", "args", None, False),
        ("check_fame_mention", "handle_mention_fame_check", "args", "<@123>", False),
        ("board_fame_mention", "handle_mention_fame_board", "extra", None, True),
        ("board_fame_mention", "handle_mention_fame_board", "extra", "unexpected", True),
    ],
)
async def test_mention_fame_subcommands_delegate_to_handlers(
    method_name: str,
    handler_attr: str,
    param_name: str,
    value: str | None,
    uses_bot: bool,
):
    bot = _make_bot()
    cog = FameCog(bot)
    context = MagicMock(spec=commands.Context)

    with patch(f"cogs.fame.{handler_attr}", new=AsyncMock()) as mock_handler:
        kwargs = {} if value is None else {param_name: value}
        await invoke_cog_command(getattr(cog, method_name), cog, context, **kwargs)

    expected_kwargs: dict[str, object] = {"bot": bot} if uses_bot else {}
    expected_kwargs["context"] = context
    expected_kwargs[param_name] = value
    mock_handler.assert_awaited_once_with(**expected_kwargs)


async def test_on_raw_reaction_add_delegates_to_handler():
    bot = _make_bot()
    cog = FameCog(bot)
    payload = MagicMock(spec=discord.RawReactionActionEvent)

    with patch("cogs.fame.handle_fame_reaction", new=AsyncMock()) as mock_handler:
        await cog.on_raw_reaction_add(payload)

    mock_handler.assert_awaited_once_with(
        bot=bot,
        payload=payload,
        debouncer=cog._edit_debouncer,
        message_locks=cog._message_locks,
    )
