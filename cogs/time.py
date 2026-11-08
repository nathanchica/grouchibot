from datetime import datetime, timezone
import discord
from discord import app_commands
from discord.ext import commands


class TimeCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="time", description="Displays the current UTC and local time.")
    async def time_command(self, interaction: discord.Interaction):
        """Slash command to get the current UTC and local time."""
        now_local = datetime.now().astimezone()
        now_utc = datetime.now(timezone.utc)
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

        await interaction.response.send_message(embed=embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(TimeCog(bot))

