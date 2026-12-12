import discord
from discord import app_commands
from discord.ext import commands

from handlers.availability.mention import handle_mention_availability
from handlers.availability.slash import (
    handle_slash_availability_clear,
    handle_slash_availability_edit,
    handle_slash_availability_pause,
    handle_slash_availability_special,
    handle_slash_availability_unpause,
    handle_slash_availability_view,
)
from services.availability.types import AvailabilityClearScope
from utils.interactions import SlashDeferPolicy, slash_defer_extras


@app_commands.guild_only()
class AvailabilityCog(
    commands.GroupCog,
    group_name="availability",
    group_description="View and manage your personal availability schedule",
):
    """Slash and mention commands for global personal availability schedules."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(
        name="view",
        description="View your availability (or another member's)",
        extras=slash_defer_extras(SlashDeferPolicy.AVAILABILITY_VIEW),
    )
    @app_commands.describe(
        user="Server member to inspect (defaults to yourself)",
        public="Post publicly in UTC with a View in My Timezone button instead of privately",
    )
    async def view_availability_slash(
        self,
        interaction: discord.Interaction,
        *,
        user: discord.Member | None = None,
        public: bool = False,
    ) -> None:
        """Displays effective availability privately in your timezone or publicly in UTC."""
        await handle_slash_availability_view(interaction=interaction, user=user, public=public)

    @app_commands.command(
        name="edit",
        description="Edit your recurring weekly availability schedule",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    async def edit_availability_slash(self, interaction: discord.Interaction) -> None:
        """Opens an ephemeral prompt with a button to edit or clear your recurring weekly schedule."""
        await handle_slash_availability_edit(interaction=interaction)

    @app_commands.command(
        name="special",
        description="Edit all of your active special hours and days off",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    async def special_availability_slash(self, interaction: discord.Interaction) -> None:
        """Opens an ephemeral prompt with a button to edit or clear all active special-date overrides."""
        await handle_slash_availability_special(interaction=interaction)

    @app_commands.command(
        name="clear",
        description="Clear your saved availability schedule",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    @app_commands.describe(scope="Which part of your saved availability to clear (defaults to all)")
    @app_commands.choices(
        scope=[
            app_commands.Choice(name="All (weekly + special)", value=AvailabilityClearScope.ALL.value),
            app_commands.Choice(name="Weekly schedule only", value=AvailabilityClearScope.WEEKLY.value),
            app_commands.Choice(name="Special hours only", value=AvailabilityClearScope.SPECIAL.value),
        ]
    )
    async def clear_availability_slash(
        self,
        interaction: discord.Interaction,
        *,
        scope: app_commands.Choice[str] | None = None,
    ) -> None:
        """Prompts for confirmation before clearing saved weekly, special, or all availability."""
        await handle_slash_availability_clear(
            interaction=interaction,
            scope=scope.value if scope is not None else AvailabilityClearScope.ALL,
        )

    @app_commands.command(
        name="pause",
        description="Pause your availability schedule (or another member's, for admins)",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    @app_commands.describe(user="(Admin only) Member whose availability to pause (defaults to yourself)")
    async def pause_availability_slash(
        self,
        interaction: discord.Interaction,
        *,
        user: discord.Member | None = None,
    ) -> None:
        """Pauses your saved availability schedule (or another member's, for admins)."""
        await handle_slash_availability_pause(interaction=interaction, user=user)

    @app_commands.command(
        name="unpause",
        description="Resume your paused availability schedule (or another member's, for admins)",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    @app_commands.describe(user="(Admin only) Member whose availability to unpause (defaults to yourself)")
    async def unpause_availability_slash(
        self,
        interaction: discord.Interaction,
        *,
        user: discord.Member | None = None,
    ) -> None:
        """Resumes your paused availability schedule (or another member's, for admins)."""
        await handle_slash_availability_unpause(interaction=interaction, user=user)

    @commands.group(name="availability", aliases=["avail"], invoke_without_command=True, case_insensitive=True)
    async def availability_group(self, context: commands.Context, *, args: str | None = None) -> None:
        """View personal availability schedules via mention commands."""
        await handle_mention_availability(bot=self.bot, context=context, args=args)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AvailabilityCog(bot))
