from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

from cogs.timeout import TimeoutCog, setup
from tests.cogs.helpers import invoke_cog_command


def _make_bot() -> MagicMock:
    return MagicMock(spec=commands.Bot)


async def test_setup_registers_timeout_cog_and_commands():
    bot = commands.Bot(command_prefix=commands.when_mentioned, intents=discord.Intents.none(), help_command=None)

    await setup(bot)

    cog = bot.get_cog("TimeoutCog")
    assert isinstance(cog, TimeoutCog)
    assert cog.bot is bot

    timeout_cmd = bot.get_command("timeout")
    assert isinstance(timeout_cmd, commands.Group)
    assert timeout_cmd.aliases == []
    assert timeout_cmd.invoke_without_command is True
    assert timeout_cmd.case_insensitive is True
    assert timeout_cmd.get_command("cancel") is not None
    assert timeout_cmd.get_command("list") is not None


@pytest.mark.parametrize(
    ("method_name", "handler_attr", "param_name", "value", "uses_bot"),
    [
        ("timeout_group", "handle_timeout", "args", None, True),
        ("timeout_group", "handle_timeout", "args", "@user 10m", True),
        ("cancel_timeout", "handle_cancel_timeout", "target", None, False),
        ("cancel_timeout", "handle_cancel_timeout", "target", "@user", False),
        ("list_timeouts", "handle_list_timeouts", "extra", None, False),
        ("list_timeouts", "handle_list_timeouts", "extra", "unexpected", False),
    ],
)
async def test_timeout_commands_delegate_to_handlers(
    method_name: str,
    handler_attr: str,
    param_name: str,
    value: str | None,
    uses_bot: bool,
):
    bot = _make_bot()
    cog = TimeoutCog(bot)
    context = MagicMock(spec=commands.Context)

    with patch(f"cogs.timeout.{handler_attr}", new=AsyncMock()) as mock_handler:
        kwargs = {} if value is None else {param_name: value}
        await invoke_cog_command(getattr(cog, method_name), cog, context, **kwargs)

    expected_kwargs: dict[str, object] = {"bot": bot} if uses_bot else {}
    expected_kwargs["context"] = context
    expected_kwargs[param_name] = value
    mock_handler.assert_awaited_once_with(**expected_kwargs)
