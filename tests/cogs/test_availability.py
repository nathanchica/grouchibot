import logging
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord import app_commands
from discord.ext import commands

from cogs.availability import AVAILABILITY_EXPIRATION_SWEEP_INTERVAL_HOURS, AvailabilityCog, setup
from services.availability.types import AvailabilityClearScope


def _make_bot(*, connect_db: bool = False) -> MagicMock:
    bot = MagicMock(spec=commands.Bot)
    bot.connect_db = connect_db
    bot.wait_until_ready = AsyncMock()
    return bot


async def test_setup_registers_availability_cog_slash_group_special_subgroup_and_mention_group() -> None:
    bot = commands.Bot(command_prefix=commands.when_mentioned, intents=discord.Intents.none(), help_command=None)
    bot.connect_db = False

    await setup(bot)

    cog = bot.get_cog("AvailabilityCog")
    assert isinstance(cog, AvailabilityCog)
    assert cog.bot is bot
    assert cog.sweep_expired_overrides.hours == AVAILABILITY_EXPIRATION_SWEEP_INTERVAL_HOURS
    assert cog.sweep_expired_overrides.is_running() is False

    slash_group = bot.tree.get_command("availability")
    assert isinstance(slash_group, app_commands.Group)
    assert slash_group.guild_only is True
    assert {cmd.name for cmd in slash_group.commands} == {"view", "edit", "special", "clear"}

    view_cmd = slash_group.get_command("view")
    assert isinstance(view_cmd, app_commands.Command)
    assert [(p.name, p.required, p.type) for p in view_cmd.parameters] == [
        ("user", False, discord.AppCommandOptionType.user),
        ("public", False, discord.AppCommandOptionType.boolean),
    ]
    assert isinstance(view_cmd._params["user"]._annotation, app_commands.transformers.MemberTransformer)

    edit_cmd = slash_group.get_command("edit")
    assert isinstance(edit_cmd, app_commands.Command)
    assert edit_cmd.parameters == []

    clear_cmd = slash_group.get_command("clear")
    assert isinstance(clear_cmd, app_commands.Command)
    assert [(p.name, p.required, p.type) for p in clear_cmd.parameters] == [
        ("scope", False, discord.AppCommandOptionType.string),
    ]
    assert [choice.value for choice in clear_cmd._params["scope"].choices] == ["all", "weekly", "special"]

    special_group = slash_group.get_command("special")
    assert isinstance(special_group, app_commands.Group)
    assert {cmd.name for cmd in special_group.commands} == {"add", "edit"}

    special_add = special_group.get_command("add")
    assert isinstance(special_add, app_commands.Command)
    assert [(p.name, p.required, p.type) for p in special_add.parameters] == [
        ("schedule", True, discord.AppCommandOptionType.string),
        ("mode", False, discord.AppCommandOptionType.string),
    ]
    assert [choice.value for choice in special_add._params["mode"].choices] == ["add", "replace"]

    special_edit = special_group.get_command("edit")
    assert isinstance(special_edit, app_commands.Command)
    assert special_edit.parameters == []

    mention_cmd = bot.get_command("availability")
    assert isinstance(mention_cmd, commands.Group)
    assert mention_cmd.aliases == ["avail"]
    assert bot.get_command("avail") is mention_cmd
    assert mention_cmd.invoke_without_command is True
    assert mention_cmd.case_insensitive is True
    assert mention_cmd.commands == set()


async def test_availability_cog_delegates_to_handlers() -> None:
    bot = _make_bot()
    cog = AvailabilityCog(bot)
    interaction = MagicMock(spec=discord.Interaction)
    member = MagicMock(spec=discord.Member)
    context = MagicMock(spec=commands.Context)

    with patch("cogs.availability.handle_slash_availability_view", new=AsyncMock()) as mock_view:
        await cog.view_availability_slash.callback(cog, interaction, user=member, public=True)
    mock_view.assert_awaited_once_with(interaction=interaction, user=member, public=True)

    with patch("cogs.availability.handle_slash_availability_edit", new=AsyncMock()) as mock_edit:
        await cog.edit_availability_slash.callback(cog, interaction)
    mock_edit.assert_awaited_once_with(interaction=interaction)

    mode_choice = app_commands.Choice(name="Add (extra hours)", value="add")
    with patch("cogs.availability.handle_slash_availability_special_add", new=AsyncMock()) as mock_add:
        await cog.special_add_slash.callback(cog, interaction, schedule="Dec 18 6-8pm", mode=mode_choice)
        await cog.special_add_slash.callback(cog, interaction, schedule="Dec 18 off")
    assert mock_add.await_count == 2
    assert mock_add.await_args_list[0].kwargs == {
        "interaction": interaction,
        "schedule": "Dec 18 6-8pm",
        "mode": "add",
    }
    assert mock_add.await_args_list[1].kwargs == {
        "interaction": interaction,
        "schedule": "Dec 18 off",
        "mode": None,
    }

    with patch("cogs.availability.handle_slash_availability_special_edit", new=AsyncMock()) as mock_sp_edit:
        await cog.special_edit_slash.callback(cog, interaction)
    mock_sp_edit.assert_awaited_once_with(interaction=interaction)

    scope_choice = app_commands.Choice(name="Weekly schedule only", value="weekly")
    with patch("cogs.availability.handle_slash_availability_clear", new=AsyncMock()) as mock_clear:
        await cog.clear_availability_slash.callback(cog, interaction, scope=scope_choice)
        await cog.clear_availability_slash.callback(cog, interaction)
    assert mock_clear.await_count == 2
    assert mock_clear.await_args_list[0].kwargs == {"interaction": interaction, "scope": "weekly"}
    assert mock_clear.await_args_list[1].kwargs == {
        "interaction": interaction,
        "scope": AvailabilityClearScope.ALL,
    }

    with patch("cogs.availability.handle_mention_availability", new=AsyncMock()) as mock_mention:
        await cog.availability_group.callback(cog, context, args="view")
    mock_mention.assert_awaited_once_with(bot=bot, context=context, args="view")


async def test_background_sweep_lifecycle_and_error_handling(caplog: pytest.LogCaptureFixture) -> None:
    bot_no_db = _make_bot(connect_db=False)
    cog_no_db = AvailabilityCog(bot_no_db)
    await cog_no_db.cog_load()
    assert cog_no_db.sweep_expired_overrides.is_running() is False

    bot_no_attr = MagicMock(spec=commands.Bot)
    cog_no_attr = AvailabilityCog(bot_no_attr)
    await cog_no_attr.cog_load()
    assert cog_no_attr.sweep_expired_overrides.is_running() is False

    bot_with_db = _make_bot(connect_db=True)
    cog = AvailabilityCog(bot_with_db)
    with patch.object(cog.sweep_expired_overrides, "start") as mock_start:
        await cog.cog_load()
    mock_start.assert_called_once_with()

    with (
        patch.object(cog.sweep_expired_overrides, "is_running", return_value=True),
        patch.object(cog.sweep_expired_overrides, "cancel") as mock_cancel,
    ):
        await cog.cog_unload()
    mock_cancel.assert_called_once_with()

    await cog.before_sweep_expired_overrides()
    bot_with_db.wait_until_ready.assert_awaited_once()

    with (
        patch("cogs.availability.is_client_initialized", return_value=False),
        patch("cogs.availability.sweep_expired_special_availability", new=AsyncMock()) as mock_sweep,
    ):
        await cog.sweep_expired_overrides.coro(cog)
    mock_sweep.assert_not_awaited()

    with (
        patch("cogs.availability.is_client_initialized", return_value=True),
        patch("cogs.availability.sweep_expired_special_availability", new=AsyncMock()) as mock_sweep,
    ):
        await cog.sweep_expired_overrides.coro(cog)
    mock_sweep.assert_awaited_once_with()

    with (
        caplog.at_level(logging.ERROR, logger="cogs.availability"),
        patch("cogs.availability.is_client_initialized", return_value=True),
        patch(
            "cogs.availability.sweep_expired_special_availability",
            new=AsyncMock(side_effect=RuntimeError("db hiccup")),
        ),
    ):
        await cog.sweep_expired_overrides.coro(cog)
    assert any("Background availability override expiration sweep failed" in rec.message for rec in caplog.records)
