from datetime import UTC, datetime

import discord
from discord import app_commands
from discord.ext import commands

from utils.interactions import SlashDeferPolicy, slash_defer_extras


class TimeCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(
        name="time",
        description="Displays the current UTC and local time.",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC_IF_COLD),
    )
    async def time_command(self, interaction: discord.Interaction):
        """Slash command to get the current UTC and local time."""
        now_utc = datetime.now(UTC)
        epoch = int(now_utc.timestamp())

        embed = discord.Embed(
            title="🕒 Current Time",
            color=0x00FFFF,
            timestamp=now_utc,
        )
        embed.add_field(
            name="UTC Time",
            value=f"`{now_utc.strftime('%Y-%m-%d %H:%M:%S UTC')}`",
            inline=False,
        )
        embed.add_field(
            name="Your Local Time",
            value=f"<t:{epoch}:F>",
            inline=False,
        )

        is_done = getattr(interaction.response, "is_done", None)
        if callable(is_done) and is_done() is True:
            await interaction.followup.send(embed=embed)
            return
        await interaction.response.send_message(embed=embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(TimeCog(bot))
