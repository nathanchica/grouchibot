from discord.ext import commands

from handlers.server_config import (
    handle_daily_levelup_config_usage,
    handle_edit_daily_levelup_config,
    handle_edit_guild_roster_watch_config,
    handle_edit_server_config,
    handle_guild_roster_watch_config_usage,
    handle_reset_daily_levelup_config,
    handle_reset_guild_roster_watch_config,
    handle_reset_server_config,
    handle_server_config_usage,
    handle_show_daily_levelup_config,
    handle_show_guild_roster_watch_config,
    handle_show_server_config,
)


class ServerConfigCog(commands.Cog):
    """Mention commands for viewing, editing, and resetting per-server configuration."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.group(name="config", invoke_without_command=True, case_insensitive=True)
    async def config_group(self, context: commands.Context) -> None:
        """Displays available per-server configuration subcommands."""
        await handle_server_config_usage(bot=self.bot, context=context)

    @config_group.command(name="show", aliases=["view"])
    async def show_config(self, context: commands.Context) -> None:
        """Displays the server's current configuration."""
        await handle_show_server_config(context=context)

    @config_group.command(name="edit", aliases=["ui"])
    async def edit_config(self, context: commands.Context) -> None:
        """Opens an interactive Discord UI panel for configuring server settings."""
        await handle_edit_server_config(bot=self.bot, context=context)

    @config_group.command(name="reset")
    async def reset_config(self, context: commands.Context) -> None:
        """Prompts for confirmation before resetting core server settings to defaults."""
        await handle_reset_server_config(context=context)

    @config_group.group(
        name="dailylevelup",
        aliases=["levelup"],
        invoke_without_command=True,
        case_insensitive=True,
    )
    async def daily_levelup_group(self, context: commands.Context) -> None:
        """Displays available daily level-up configuration subcommands."""
        await handle_daily_levelup_config_usage(bot=self.bot, context=context)

    @daily_levelup_group.command(name="show", aliases=["view"])
    async def show_daily_levelup_config(self, context: commands.Context) -> None:
        """Displays the server's current daily level-up configuration."""
        await handle_show_daily_levelup_config(context=context)

    @daily_levelup_group.command(name="edit", aliases=["ui"])
    async def edit_daily_levelup_config(self, context: commands.Context) -> None:
        """Opens an interactive Discord UI panel for configuring daily level-up announcements."""
        await handle_edit_daily_levelup_config(bot=self.bot, context=context)

    @daily_levelup_group.command(name="reset")
    async def reset_daily_levelup_config(self, context: commands.Context) -> None:
        """Prompts for confirmation before resetting daily level-up settings."""
        await handle_reset_daily_levelup_config(context=context)

    @config_group.group(
        name="guildrosterwatch",
        aliases=["guildwatch"],
        invoke_without_command=True,
        case_insensitive=True,
    )
    async def guild_roster_watch_group(self, context: commands.Context) -> None:
        """Displays available guild roster watch configuration subcommands."""
        await handle_guild_roster_watch_config_usage(bot=self.bot, context=context)

    @guild_roster_watch_group.command(name="show", aliases=["view"])
    async def show_guild_roster_watch_config(self, context: commands.Context) -> None:
        """Displays the server's current guild roster watch configuration."""
        await handle_show_guild_roster_watch_config(context=context)

    @guild_roster_watch_group.command(name="edit", aliases=["ui"])
    async def edit_guild_roster_watch_config(self, context: commands.Context) -> None:
        """Opens an interactive Discord UI panel for configuring guild roster watch."""
        await handle_edit_guild_roster_watch_config(bot=self.bot, context=context)

    @guild_roster_watch_group.command(name="reset")
    async def reset_guild_roster_watch_config(self, context: commands.Context) -> None:
        """Prompts for confirmation before resetting guild roster watch settings."""
        await handle_reset_guild_roster_watch_config(context=context)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ServerConfigCog(bot))
