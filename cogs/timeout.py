from discord.ext import commands

from handlers.timeout import handle_cancel_timeout, handle_list_timeouts, handle_timeout


class TimeoutCog(commands.Cog):
    """Mention commands for timing users out from using bot commands."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.group(name="timeout", invoke_without_command=True, case_insensitive=True)
    async def timeout_group(self, context: commands.Context, *, args: str | None = None) -> None:
        """Times out a member for a duration, or displays usage when called without arguments."""
        await handle_timeout(bot=self.bot, context=context, args=args)

    @timeout_group.command(name="cancel")
    async def cancel_timeout(self, context: commands.Context, *, target: str | None = None) -> None:
        """Ends a user's active timeout early."""
        await handle_cancel_timeout(db=self.bot.db, context=context, target=target)

    @timeout_group.command(name="list")
    async def list_timeouts(self, context: commands.Context, *, extra: str | None = None) -> None:
        """Lists all currently timed-out users and when their timeouts expire."""
        await handle_list_timeouts(db=self.bot.db, context=context, extra=extra)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TimeoutCog(bot))
