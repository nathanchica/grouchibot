from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord import app_commands
from discord.ext import commands

from cogs.availability import AvailabilityCog, setup
from tests.cogs.helpers import invoke_cog_command
from utils.interactions import SLASH_DEFER_POLICY_EXTRA_KEY, SlashDeferPolicy


def _make_bot() -> MagicMock:
    return MagicMock(spec=commands.Bot)


async def test_setup_registers_availability_cog_slash_command_and_mention_group() -> None:
    bot = commands.Bot(command_prefix=commands.when_mentioned, intents=discord.Intents.none(), help_command=None)

    await setup(bot)

    cog = bot.get_cog("AvailabilityCog")
    assert isinstance(cog, AvailabilityCog)
    assert cog.bot is bot
    assert not hasattr(cog, "sweep_expired_overrides")

    slash_cmd = bot.tree.get_command("availability")
    assert isinstance(slash_cmd, app_commands.Command)
    assert slash_cmd.qualified_name == "availability"
    assert slash_cmd.guild_only is True
    assert slash_cmd.extras.get(SLASH_DEFER_POLICY_EXTRA_KEY) is SlashDeferPolicy.EPHEMERAL_UNLESS_PUBLIC
    assert [(p.name, p.required, p.type) for p in slash_cmd.parameters] == [
        ("user", False, discord.AppCommandOptionType.user),
        ("public", False, discord.AppCommandOptionType.boolean),
    ]
    assert isinstance(slash_cmd._params["user"]._annotation, app_commands.transformers.MemberTransformer)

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

    with patch("cogs.availability.handle_slash_availability", new=AsyncMock()) as mock_slash:
        await invoke_cog_command(cog.availability_slash, cog, interaction, user=member, public=True)
    mock_slash.assert_awaited_once_with(interaction=interaction, user=member, public=True)

    with patch("cogs.availability.handle_mention_availability", new=AsyncMock()) as mock_mention:
        await invoke_cog_command(cog.availability_group, cog, context, args="view")
    mock_mention.assert_awaited_once_with(bot=bot, context=context, args="view")
