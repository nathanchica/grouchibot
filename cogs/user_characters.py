import discord
from discord import app_commands
from discord.ext import commands

from handlers.user_characters.mention import handle_mention_characters, handle_mention_who
from handlers.user_characters.slash import (
    handle_slash_characters_add,
    handle_slash_characters_list,
    handle_slash_characters_noreg,
    handle_slash_characters_remove,
    handle_slash_characters_remove_autocomplete,
    handle_slash_characters_view,
    handle_slash_characters_view_autocomplete,
    handle_slash_characters_who,
)
from utils.interactions import SlashDeferPolicy, slash_defer_extras


@app_commands.guild_only()
class UserCharactersCog(
    commands.GroupCog,
    group_name="characters",
    group_description="Register, list, and view game characters",
):
    """Slash and mention commands for global per-user character registration and ClassicRank lookup."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def _autocomplete_remove_character(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return await handle_slash_characters_remove_autocomplete(
            interaction=interaction,
            current=current,
        )

    async def _autocomplete_view_character(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return await handle_slash_characters_view_autocomplete(
            interaction=interaction,
            current=current,
        )

    @app_commands.command(
        name="add",
        description="Register a new game character",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    @app_commands.describe(
        character_name="Character name (up to 25 characters)",
        user="(Admin only) Member to register the character for",
    )
    async def add_character_slash(
        self,
        interaction: discord.Interaction,
        *,
        character_name: str,
        user: discord.Member | None = None,
    ) -> None:
        """Registers a new character for your account (or a member's, for admins)."""
        await handle_slash_characters_add(interaction=interaction, character_name=character_name, user=user)

    @app_commands.command(
        name="remove",
        description="Remove one of your registered game characters",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    @app_commands.describe(
        character_name="Registered character name to remove",
        user="(Admin only) Member to remove the character from",
    )
    @app_commands.autocomplete(character_name=_autocomplete_remove_character)
    async def remove_character_slash(
        self,
        interaction: discord.Interaction,
        *,
        character_name: str,
        user: discord.Member | None = None,
    ) -> None:
        """Removes one of your registered characters by name (or a member's, for admins)."""
        await handle_slash_characters_remove(interaction=interaction, character_name=character_name, user=user)

    @app_commands.command(
        name="list",
        description="List registered characters in this server (or a specific member's)",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC),
    )
    @app_commands.describe(user="Server member to inspect (omit to list all characters in this server)")
    async def list_characters_slash(
        self,
        interaction: discord.Interaction,
        *,
        user: discord.Member | None = None,
    ) -> None:
        """Lists registered characters in this server, or a specific member's characters."""
        await handle_slash_characters_list(interaction=interaction, user=user)

    @app_commands.command(
        name="noreg",
        description="(Admin only) List server members without a registered character",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL_UNLESS_PUBLIC),
    )
    @app_commands.describe(
        role="Optional role to filter server members by",
        public="Post the list publicly in this channel instead of privately",
    )
    async def noreg_characters_slash(
        self,
        interaction: discord.Interaction,
        *,
        role: discord.Role | None = None,
        public: bool = False,
    ) -> None:
        """Lists server members without a registered character, optionally filtered by role."""
        await handle_slash_characters_noreg(interaction=interaction, role=role, public=public)

    @app_commands.command(
        name="view",
        description="View a character's job, level, and in-game fame",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC),
    )
    @app_commands.describe(character_name="Character name to look up on ClassicRank")
    @app_commands.autocomplete(character_name=_autocomplete_view_character)
    async def view_character_slash(
        self,
        interaction: discord.Interaction,
        *,
        character_name: str,
    ) -> None:
        """Looks up a character on ClassicRank and displays their profile."""
        await handle_slash_characters_view(interaction=interaction, character_name=character_name)

    @app_commands.command(
        name="who",
        description="Look up which server member owns a registered character",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL_UNLESS_PUBLIC),
    )
    @app_commands.describe(
        character_name="Registered character name to look up",
        public="Post the result publicly in this channel instead of privately",
    )
    async def who_character_slash(
        self,
        interaction: discord.Interaction,
        *,
        character_name: str,
        public: bool = False,
    ) -> None:
        """Looks up which server member owns a registered character."""
        await handle_slash_characters_who(
            interaction=interaction,
            character_name=character_name,
            public=public,
        )

    @commands.command(name="who")
    async def who_character_mention(self, context: commands.Context, *, args: str | None = None) -> None:
        """Looks up which server member owns a registered character via mention command."""
        await handle_mention_who(bot=self.bot, context=context, args=args)

    @commands.group(name="characters", aliases=["chars"], invoke_without_command=True, case_insensitive=True)
    async def characters_group(self, context: commands.Context, *, args: str | None = None) -> None:
        """Register, list, and view game characters via mention commands."""
        await handle_mention_characters(bot=self.bot, context=context, args=args)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(UserCharactersCog(bot))
