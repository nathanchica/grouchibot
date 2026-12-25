from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord import app_commands
from discord.ext import commands

from cogs.user_characters import UserCharactersCog, setup
from tests.cogs.helpers import invoke_cog_command
from utils.interactions import SLASH_DEFER_POLICY_EXTRA_KEY, SlashDeferPolicy


def _make_bot() -> MagicMock:
    return MagicMock(spec=commands.Bot)


async def test_setup_registers_user_characters_cog_slash_group_autocomplete_and_mention_command():
    bot = commands.Bot(command_prefix=commands.when_mentioned, intents=discord.Intents.none(), help_command=None)

    await setup(bot)

    cog = bot.get_cog("UserCharactersCog")
    assert isinstance(cog, UserCharactersCog)
    assert cog.bot is bot

    slash_group = bot.tree.get_command("characters")
    assert isinstance(slash_group, app_commands.Group)
    assert slash_group.guild_only is True
    assert {cmd.name for cmd in slash_group.commands} == {"add", "remove", "list", "noreg", "view", "who"}

    add_cmd = slash_group.get_command("add")
    assert isinstance(add_cmd, app_commands.Command)
    assert add_cmd.extras[SLASH_DEFER_POLICY_EXTRA_KEY] is SlashDeferPolicy.EPHEMERAL
    assert [(p.name, p.required, p.type) for p in add_cmd.parameters] == [
        ("character_name", True, discord.AppCommandOptionType.string),
        ("user", False, discord.AppCommandOptionType.user),
    ]

    remove_cmd = slash_group.get_command("remove")
    assert isinstance(remove_cmd, app_commands.Command)
    assert remove_cmd.extras[SLASH_DEFER_POLICY_EXTRA_KEY] is SlashDeferPolicy.EPHEMERAL
    assert [(p.name, p.required, p.type) for p in remove_cmd.parameters] == [
        ("character_name", True, discord.AppCommandOptionType.string),
        ("user", False, discord.AppCommandOptionType.user),
    ]
    assert remove_cmd._params["character_name"].autocomplete is cog._autocomplete_remove_character.__func__

    list_cmd = slash_group.get_command("list")
    assert isinstance(list_cmd, app_commands.Command)
    assert list_cmd.extras[SLASH_DEFER_POLICY_EXTRA_KEY] is SlashDeferPolicy.PUBLIC
    assert [(p.name, p.required, p.type) for p in list_cmd.parameters] == [
        ("user", False, discord.AppCommandOptionType.user),
    ]

    noreg_cmd = slash_group.get_command("noreg")
    assert isinstance(noreg_cmd, app_commands.Command)
    assert noreg_cmd.extras[SLASH_DEFER_POLICY_EXTRA_KEY] is SlashDeferPolicy.EPHEMERAL_UNLESS_PUBLIC
    assert [(p.name, p.required, p.type) for p in noreg_cmd.parameters] == [
        ("role", False, discord.AppCommandOptionType.role),
        ("public", False, discord.AppCommandOptionType.boolean),
    ]

    view_cmd = slash_group.get_command("view")
    assert isinstance(view_cmd, app_commands.Command)
    assert view_cmd.extras[SLASH_DEFER_POLICY_EXTRA_KEY] is SlashDeferPolicy.PUBLIC
    assert [(p.name, p.required, p.type) for p in view_cmd.parameters] == [
        ("character_name", True, discord.AppCommandOptionType.string),
    ]
    assert view_cmd._params["character_name"].autocomplete is cog._autocomplete_view_character.__func__

    who_cmd = slash_group.get_command("who")
    assert isinstance(who_cmd, app_commands.Command)
    assert who_cmd.extras[SLASH_DEFER_POLICY_EXTRA_KEY] is SlashDeferPolicy.EPHEMERAL_UNLESS_PUBLIC
    assert [(p.name, p.required, p.type) for p in who_cmd.parameters] == [
        ("character_name", True, discord.AppCommandOptionType.string),
        ("public", False, discord.AppCommandOptionType.boolean),
    ]
    assert who_cmd._params["character_name"].autocomplete is None

    who_mention = bot.get_command("who")
    assert isinstance(who_mention, commands.Command)
    assert not isinstance(who_mention, commands.Group)
    assert who_mention.aliases == []

    chars_group = bot.get_command("characters")
    assert isinstance(chars_group, commands.Group)
    assert chars_group.aliases == ["chars"]
    assert bot.get_command("chars") is chars_group


async def test_user_characters_cog_delegates_to_handlers():
    bot = _make_bot()
    cog = UserCharactersCog(bot)
    interaction = MagicMock(spec=discord.Interaction)
    context = MagicMock(spec=commands.Context)
    member = MagicMock(spec=discord.Member)
    autocomplete_choices = [app_commands.Choice(name="Hero", value="Hero")]

    with patch("cogs.user_characters.handle_slash_characters_add", new=AsyncMock()) as mock_add:
        await invoke_cog_command(cog.add_character_slash, cog, interaction, character_name="Hero")
    mock_add.assert_awaited_once_with(interaction=interaction, character_name="Hero", user=None)
    with patch("cogs.user_characters.handle_slash_characters_add", new=AsyncMock()) as mock_add_admin:
        await invoke_cog_command(cog.add_character_slash, cog, interaction, character_name="Hero", user=member)
    mock_add_admin.assert_awaited_once_with(interaction=interaction, character_name="Hero", user=member)

    with patch("cogs.user_characters.handle_slash_characters_remove", new=AsyncMock()) as mock_remove:
        await invoke_cog_command(cog.remove_character_slash, cog, interaction, character_name="Hero")
    mock_remove.assert_awaited_once_with(interaction=interaction, character_name="Hero", user=None)
    with patch("cogs.user_characters.handle_slash_characters_remove", new=AsyncMock()) as mock_remove_admin:
        await invoke_cog_command(cog.remove_character_slash, cog, interaction, character_name="Hero", user=member)
    mock_remove_admin.assert_awaited_once_with(interaction=interaction, character_name="Hero", user=member)

    with patch(
        "cogs.user_characters.handle_slash_characters_remove_autocomplete",
        new=AsyncMock(return_value=autocomplete_choices),
    ) as mock_ac:
        returned = await cog._autocomplete_remove_character(interaction, "he")
    assert returned == autocomplete_choices
    mock_ac.assert_awaited_once_with(interaction=interaction, current="he")

    with patch("cogs.user_characters.handle_slash_characters_list", new=AsyncMock()) as mock_list:
        await invoke_cog_command(cog.list_characters_slash, cog, interaction)
        await invoke_cog_command(cog.list_characters_slash, cog, interaction, user=member)
    assert mock_list.await_count == 2
    assert mock_list.await_args_list[0].kwargs == {"interaction": interaction, "user": None}
    assert mock_list.await_args_list[1].kwargs == {"interaction": interaction, "user": member}

    role = MagicMock(spec=discord.Role)
    with patch("cogs.user_characters.handle_slash_characters_noreg", new=AsyncMock()) as mock_noreg:
        await invoke_cog_command(cog.noreg_characters_slash, cog, interaction)
        await invoke_cog_command(cog.noreg_characters_slash, cog, interaction, role=role, public=True)
    assert mock_noreg.await_count == 2
    assert mock_noreg.await_args_list[0].kwargs == {"interaction": interaction, "role": None, "public": False}
    assert mock_noreg.await_args_list[1].kwargs == {"interaction": interaction, "role": role, "public": True}

    with patch("cogs.user_characters.handle_slash_characters_view", new=AsyncMock()) as mock_view:
        await invoke_cog_command(cog.view_character_slash, cog, interaction, character_name="Asianeu")
    mock_view.assert_awaited_once_with(interaction=interaction, character_name="Asianeu")

    with patch(
        "cogs.user_characters.handle_slash_characters_view_autocomplete",
        new=AsyncMock(return_value=autocomplete_choices),
    ) as mock_view_ac:
        returned_view = await cog._autocomplete_view_character(interaction, "as")
    assert returned_view == autocomplete_choices
    mock_view_ac.assert_awaited_once_with(interaction=interaction, current="as")

    with patch("cogs.user_characters.handle_slash_characters_who", new=AsyncMock()) as mock_who:
        await invoke_cog_command(cog.who_character_slash, cog, interaction, character_name="Hero")
        await invoke_cog_command(cog.who_character_slash, cog, interaction, character_name="Hero", public=True)
    assert mock_who.await_count == 2
    assert mock_who.await_args_list[0].kwargs == {
        "interaction": interaction,
        "character_name": "Hero",
        "public": False,
    }
    assert mock_who.await_args_list[1].kwargs == {
        "interaction": interaction,
        "character_name": "Hero",
        "public": True,
    }

    with patch("cogs.user_characters.handle_mention_who", new=AsyncMock()) as mock_mention_who:
        await invoke_cog_command(cog.who_character_mention, cog, context)
        await invoke_cog_command(cog.who_character_mention, cog, context, args="Hero")
    assert mock_mention_who.await_count == 2
    assert mock_mention_who.await_args_list[0].kwargs == {"bot": bot, "context": context, "args": None}
    assert mock_mention_who.await_args_list[1].kwargs == {"bot": bot, "context": context, "args": "Hero"}

    with patch("cogs.user_characters.handle_mention_characters", new=AsyncMock()) as mock_mention:
        await invoke_cog_command(cog.characters_group, cog, context)
        await invoke_cog_command(cog.characters_group, cog, context, args="add Hero")
    assert mock_mention.await_count == 2
    assert mock_mention.await_args_list[0].kwargs == {"bot": bot, "context": context, "args": None}
    assert mock_mention.await_args_list[1].kwargs == {"bot": bot, "context": context, "args": "add Hero"}
