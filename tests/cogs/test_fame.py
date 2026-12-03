from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord import app_commands
from discord.ext import commands

from cogs.fame import FameCog, setup
from command_docs.fame import DEFAME_COMMAND_DOCS, FAME_COMMAND_DOCS
from db.constants import FameSource
from utils.constants import MAX_FAME_MESSAGE_LENGTH
from utils.lock import KeyedAsyncLock
from views.fame.card import GiveFameButton


def _make_bot() -> MagicMock:
    bot = MagicMock(spec=commands.Bot)
    bot.db = MagicMock()
    return bot


async def test_setup_registers_fame_cog_commands_and_dynamic_item():
    bot = commands.Bot(command_prefix=commands.when_mentioned, intents=discord.Intents.none(), help_command=None)

    with patch.object(bot, "add_dynamic_items", wraps=bot.add_dynamic_items) as spy_add_dynamic_items:
        await setup(bot)

    cog = bot.get_cog("FameCog")
    assert isinstance(cog, FameCog)
    assert cog.bot is bot
    assert isinstance(cog._mention_locks, KeyedAsyncLock)
    spy_add_dynamic_items.assert_called_once_with(GiveFameButton)

    # Slash group & subcommands
    slash_group = bot.tree.get_command("fame")
    assert isinstance(slash_group, app_commands.Group)
    assert slash_group.description == "Fame related commands"
    assert slash_group.guild_only is True
    assert {cmd.name for cmd in slash_group.commands} == {"raise", "drop", "set", "check", "board"}

    for subcommand_name in ("raise", "drop"):
        subcommand = slash_group.get_command(subcommand_name)
        assert isinstance(subcommand, app_commands.Command)
        params = {param.name: param for param in subcommand.parameters}
        assert params["user"].required is True
        assert params["message"].required is False
        assert params["message"].min_value == 1
        assert params["message"].max_value == MAX_FAME_MESSAGE_LENGTH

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


async def test_cog_load_registers_give_fame_dynamic_item():
    bot = _make_bot()
    cog = FameCog(bot)

    await cog.cog_load()

    bot.add_dynamic_items.assert_called_once_with(GiveFameButton)


@pytest.mark.parametrize(
    ("method_name", "message", "expected_delta", "expected_action", "expected_action_past", "expected_source"),
    [
        ("raise_fame", None, 1, "raise", "raised", FameSource.FAME_RAISE_COMMAND),
        ("raise_fame", "nice play", 1, "raise", "raised", FameSource.FAME_RAISE_COMMAND),
        ("drop_fame", None, -1, "drop", "dropped", FameSource.FAME_DROP_COMMAND),
        ("drop_fame", "too salty", -1, "drop", "dropped", FameSource.FAME_DROP_COMMAND),
    ],
)
async def test_slash_adjust_fame_commands_delegate_to_handler(
    method_name: str,
    message: str | None,
    expected_delta: int,
    expected_action: str,
    expected_action_past: str,
    expected_source: FameSource,
):
    bot = _make_bot()
    cog = FameCog(bot)
    interaction = MagicMock(spec=discord.Interaction)
    target = MagicMock(spec=discord.Member)

    with patch("cogs.fame.handle_slash_adjust_fame", new=AsyncMock()) as mock_handler:
        command = getattr(cog, method_name)
        kwargs = {} if message is None else {"message": message}
        await command.callback(cog, interaction, target, **kwargs)

    mock_handler.assert_awaited_once_with(
        db=bot.db,
        interaction=interaction,
        user=target,
        delta=expected_delta,
        action=expected_action,
        action_past=expected_action_past,
        source=expected_source,
        message=message,
    )


async def test_slash_set_fame_delegates_to_handler():
    bot = _make_bot()
    cog = FameCog(bot)
    interaction = MagicMock(spec=discord.Interaction)
    target = MagicMock(spec=discord.Member)

    with patch("cogs.fame.handle_slash_set_fame", new=AsyncMock()) as mock_handler:
        await cog.set_fame.callback(cog, interaction, user=target, value=42)

    mock_handler.assert_awaited_once_with(
        db=bot.db,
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
            await cog.check_fame.callback(cog, interaction)
        else:
            await cog.check_fame.callback(cog, interaction, target)

    mock_handler.assert_awaited_once_with(
        db=bot.db,
        interaction=interaction,
        user=target,
    )


async def test_slash_board_delegates_to_handler():
    bot = _make_bot()
    cog = FameCog(bot)
    interaction = MagicMock(spec=discord.Interaction)

    with patch("cogs.fame.handle_slash_fame_board", new=AsyncMock()) as mock_handler:
        await cog.board.callback(cog, interaction)

    mock_handler.assert_awaited_once_with(
        db=bot.db,
        interaction=interaction,
    )


@pytest.mark.parametrize(
    (
        "method_name",
        "args",
        "expected_action",
        "expected_action_past",
        "expected_delta",
        "expected_source",
        "expected_doc",
        "expected_path",
    ),
    [
        ("fame_group", None, "raise", "raised", 1, FameSource.FAME_MENTION_COMMAND, FAME_COMMAND_DOCS, "fame"),
        (
            "fame_group",
            "<@123> gg",
            "raise",
            "raised",
            1,
            FameSource.FAME_MENTION_COMMAND,
            FAME_COMMAND_DOCS,
            "fame",
        ),
        ("defame_group", None, "drop", "dropped", -1, FameSource.DEFAME_MENTION_COMMAND, DEFAME_COMMAND_DOCS, "defame"),
        (
            "defame_group",
            "<@123> boo",
            "drop",
            "dropped",
            -1,
            FameSource.DEFAME_MENTION_COMMAND,
            DEFAME_COMMAND_DOCS,
            "defame",
        ),
    ],
)
async def test_mention_fame_groups_delegate_to_handler(
    method_name: str,
    args: str | None,
    expected_action: str,
    expected_action_past: str,
    expected_delta: int,
    expected_source: FameSource,
    expected_doc: object,
    expected_path: str,
):
    bot = _make_bot()
    cog = FameCog(bot)
    context = MagicMock(spec=commands.Context)

    with patch("cogs.fame.handle_mention_fame", new=AsyncMock()) as mock_handler:
        kwargs = {} if args is None else {"args": args}
        await getattr(cog, method_name).callback(cog, context, **kwargs)

    mock_handler.assert_awaited_once_with(
        bot=bot,
        mention_locks=cog._mention_locks,
        context=context,
        args=args,
        action=expected_action,
        action_past=expected_action_past,
        delta=expected_delta,
        source=expected_source,
        doc=expected_doc,
        command_path=expected_path,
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
        await getattr(cog, method_name).callback(cog, context, **kwargs)

    expected_kwargs = {"bot": bot} if uses_bot else {"db": bot.db}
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
        db=bot.db,
        payload=payload,
    )
