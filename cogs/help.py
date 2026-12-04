from discord.ext import commands

from handlers.help import handle_help


class HelpCog(commands.Cog):
    """Mention command for displaying available top-level bot commands."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.command(name="help")
    async def help_command(self, context: commands.Context) -> None:
        """Displays available top-level mention commands and their usage."""
        await handle_help(bot=self.bot, context=context)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(HelpCog(bot))
