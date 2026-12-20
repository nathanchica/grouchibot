from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

from cogs.profile import ProfileCog, setup
from tests.cogs.helpers import invoke_cog_command


def _make_bot() -> MagicMock:
    return MagicMock(spec=commands.Bot)


async def test_setup_registers_profile_cog_and_command_tree():
    bot = commands.Bot(command_prefix=commands.when_mentioned, intents=discord.Intents.none(), help_command=None)

    await setup(bot)

    cog = bot.get_cog("ProfileCog")
    assert isinstance(cog, ProfileCog)
    assert cog.bot is bot

    profile_cmd = bot.get_command("profile")
    assert isinstance(profile_cmd, commands.Group)
    assert profile_cmd.invoke_without_command is True
    assert profile_cmd.case_insensitive is True

    set_cmd = profile_cmd.get_command("set")
    assert isinstance(set_cmd, commands.Group)
    assert set_cmd.invoke_without_command is True
    assert set_cmd.case_insensitive is True
    assert {cmd.name for cmd in set_cmd.commands} == {"avatar", "banner", "nick", "bio"}
    set_bio_cmd = set_cmd.get_command("bio")
    assert set_bio_cmd is not None
    assert set_bio_cmd.aliases == ["description"]

    reset_cmd = profile_cmd.get_command("reset")
    assert isinstance(reset_cmd, commands.Group)
    assert reset_cmd.invoke_without_command is True
    assert reset_cmd.case_insensitive is True
    assert {cmd.name for cmd in reset_cmd.commands} == {"avatar", "banner", "nick", "bio", "all"}
    reset_bio_cmd = reset_cmd.get_command("bio")
    assert reset_bio_cmd is not None
    assert reset_bio_cmd.aliases == ["description"]


@pytest.mark.parametrize(
    ("method_name", "handler_attr"),
    [
        ("profile_group", "handle_profile_usage"),
        ("set_group", "handle_profile_set_usage"),
        ("reset_group", "handle_profile_reset_usage"),
    ],
)
async def test_profile_group_commands_delegate_usage_handlers(method_name: str, handler_attr: str):
    bot = _make_bot()
    cog = ProfileCog(bot)
    context = MagicMock(spec=commands.Context)

    with patch(f"cogs.profile.{handler_attr}", new=AsyncMock()) as mock_handler:
        await invoke_cog_command(getattr(cog, method_name), cog, context)

    mock_handler.assert_awaited_once_with(bot=bot, context=context)


@pytest.mark.parametrize(
    ("method_name", "handler_attr", "call_kwargs", "expected_handler_kwargs"),
    [
        ("set_avatar", "handle_profile_set_image", {}, {"field_name": "avatar", "extra": None}),
        ("set_avatar", "handle_profile_set_image", {"extra": "extra"}, {"field_name": "avatar", "extra": "extra"}),
        ("set_banner", "handle_profile_set_image", {}, {"field_name": "banner", "extra": None}),
        ("set_banner", "handle_profile_set_image", {"extra": "extra"}, {"field_name": "banner", "extra": "extra"}),
        ("set_nick", "handle_profile_set_nick", {}, {"nickname": None}),
        ("set_nick", "handle_profile_set_nick", {"nickname": "Grouch"}, {"nickname": "Grouch"}),
        ("set_bio", "handle_profile_set_bio", {}, {"bio": None}),
        ("set_bio", "handle_profile_set_bio", {"bio": "Hello world"}, {"bio": "Hello world"}),
        ("reset_avatar", "handle_profile_reset_fields", {}, {"fields": ("avatar",), "label": "avatar"}),
        ("reset_banner", "handle_profile_reset_fields", {}, {"fields": ("banner",), "label": "banner"}),
        ("reset_nick", "handle_profile_reset_fields", {}, {"fields": ("nick",), "label": "nickname"}),
        ("reset_bio", "handle_profile_reset_fields", {}, {"fields": ("bio",), "label": "bio"}),
        (
            "reset_all",
            "handle_profile_reset_fields",
            {},
            {"fields": ("nick", "avatar", "banner", "bio"), "label": "profile"},
        ),
    ],
)
async def test_profile_subcommands_delegate_to_handlers(
    method_name: str,
    handler_attr: str,
    call_kwargs: dict[str, object],
    expected_handler_kwargs: dict[str, object],
):
    bot = _make_bot()
    cog = ProfileCog(bot)
    context = MagicMock(spec=commands.Context)

    with patch(f"cogs.profile.{handler_attr}", new=AsyncMock()) as mock_handler:
        await invoke_cog_command(getattr(cog, method_name), cog, context, **call_kwargs)

    mock_handler.assert_awaited_once_with(bot=bot, context=context, **expected_handler_kwargs)
