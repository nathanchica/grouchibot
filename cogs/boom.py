from discord.ext import commands

from handlers.boom import handle_boom


class BoomCog(commands.Cog):
    """Hidden mention command for overlaying the destroyed banner on a user's avatar."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.command(name="boom", hidden=True)
    async def boom_command(self, context: commands.Context, *, args: str | None = None) -> None:
        """Replies with the mentioned user's avatar overlaid with the destroyed banner."""
        await handle_boom(context=context, args=args)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(BoomCog(bot))
