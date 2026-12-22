import discord
from discord import app_commands
from discord.ext import commands

from handlers.availability.mention import handle_mention_availability
from handlers.availability.slash import handle_slash_availability
from utils.interactions import SlashDeferPolicy, slash_defer_extras


class AvailabilityCog(commands.Cog):
    """Slash and mention commands for global personal availability schedules."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(
        name="availability",
        description="View and manage your availability (or view another member's)",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL_UNLESS_PUBLIC),
    )
    @app_commands.guild_only()
    @app_commands.describe(
        user="Server member to inspect (defaults to yourself)",
        public="Post publicly in UTC with a View in My Timezone button instead of privately",
    )
    async def availability_slash(
        self,
        interaction: discord.Interaction,
        *,
        user: discord.Member | None = None,
        public: bool = False,
    ) -> None:
        """Displays effective availability privately in your timezone or publicly in UTC."""
        await handle_slash_availability(interaction=interaction, user=user, public=public)

    @commands.group(name="availability", aliases=["avail"], invoke_without_command=True, case_insensitive=True)
    async def availability_group(self, context: commands.Context, *, args: str | None = None) -> None:
        """View personal availability schedules via mention commands."""
        await handle_mention_availability(bot=self.bot, context=context, args=args)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AvailabilityCog(bot))
