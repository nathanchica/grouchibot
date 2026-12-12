import discord
from discord import app_commands
from discord.ext import commands

from handlers.user_settings.mention import handle_mention_settings
from handlers.user_settings.slash import (
    handle_slash_settings_timezone,
    handle_slash_settings_timezone_autocomplete,
    handle_slash_settings_view,
)
from utils.interactions import SlashDeferPolicy, slash_defer_extras


@app_commands.guild_only()
class UserSettingsCog(
    commands.GroupCog,
    group_name="settings",
    group_description="View and manage your personal bot settings",
):
    """Slash commands (and mention redirect) for personal cross-server user settings."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def _autocomplete_timezone(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return await handle_slash_settings_timezone_autocomplete(
            interaction=interaction,
            current=current,
        )

    @app_commands.command(
        name="view",
        description="View your personal settings",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    async def view_settings_slash(self, interaction: discord.Interaction) -> None:
        """Displays your personal settings card ephemerally."""
        await handle_slash_settings_view(interaction=interaction)

    @app_commands.command(
        name="timezone",
        description="Set or clear your personal timezone",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    @app_commands.describe(
        timezone="Timezone (e.g. America/Los_Angeles, PST, Tokyo, or 'clear' to unset)",
    )
    @app_commands.autocomplete(timezone=_autocomplete_timezone)
    async def timezone_settings_slash(
        self,
        interaction: discord.Interaction,
        *,
        timezone: str,
    ) -> None:
        """Sets or clears your personal timezone ephemerally."""
        await handle_slash_settings_timezone(interaction=interaction, timezone=timezone)

    @commands.command(name="settings")
    async def settings_mention(self, context: commands.Context, *, args: str | None = None) -> None:
        """Directs mention callers to use `/settings` slash commands."""
        del args
        await handle_mention_settings(context=context)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(UserSettingsCog(bot))
