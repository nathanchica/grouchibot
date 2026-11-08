import discord
from discord import app_commands
from discord.ext import commands

from db import get_user_fame_profile, raise_user_fame


class FameCog(commands.GroupCog, group_name="fame", group_description="Fame related commands"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="raise", description="Raise a user's fame level by 1")
    @app_commands.describe(user="The server member to give fame to")
    async def raise_fame(self, interaction: discord.Interaction, user: discord.Member):
        """Increments the target user's fame level by 1 (once per user per UTC day)."""
        if not interaction.guild:
            await interaction.response.send_message(
                "❌ This command can only be used within a server.",
                ephemeral=True,
            )
            return

        if user.id == interaction.user.id:
            await interaction.response.send_message(
                "❌ You cannot raise your own fame!",
                ephemeral=True,
            )
            return

        if user.bot:
            await interaction.response.send_message(
                "❌ You cannot give fame to a bot!",
                ephemeral=True,
            )
            return

        db = getattr(self.bot, "db", None)
        if db is None:
            await interaction.response.send_message(
                "⚠️ Database is not connected. Please ensure MongoDB is configured.",
                ephemeral=True,
            )
            return

        result = await raise_user_fame(
            db=db,
            server_id=str(interaction.guild.id),
            giver_id=str(interaction.user.id),
            receiver_id=str(user.id),
        )

        if not result.success:
            await interaction.response.send_message(
                f"❌ {result.message}",
                ephemeral=True,
            )
            return

        formatted_fame = str(result.new_total)
        embed = discord.Embed(
            title="Fame raised!",
            description=(
                f"{interaction.user.mention} has raised {user.mention}'s level of fame!\n\n"
                f"**{user.display_name}**'s fame is now `{formatted_fame}`."
            ),
            color=0x00FFFF,
        )
        embed.set_thumbnail(url=user.display_avatar.url)
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="check", description="Check a user's fame level")
    @app_commands.describe(user="The server member to check (defaults to yourself)")
    async def check_fame(
        self,
        interaction: discord.Interaction,
        user: discord.Member | None = None,
    ):
        """Displays the fame level of a server member without altering database records."""
        if not interaction.guild:
            await interaction.response.send_message(
                "❌ This command can only be used within a server.",
                ephemeral=True,
            )
            return

        target = user or interaction.user
        db = getattr(self.bot, "db", None)
        if db is None:
            await interaction.response.send_message(
                "⚠️ Database is not connected. Please ensure MongoDB is configured.",
                ephemeral=True,
            )
            return

        profile = await get_user_fame_profile(
            db=db,
            server_id=str(interaction.guild.id),
            user_id=str(target.id),
        )

        formatted_fame = str(profile.total_fame)
        embed = discord.Embed(
            title=target.display_name,
            url=f"https://discord.com/users/{target.id}",
            color=0x00FFFF,
        )
        embed.add_field(name="Fame", value=f"`{formatted_fame}`", inline=True)

        embed.set_thumbnail(url=target.display_avatar.url)
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="board", description="Fame report")
    async def board(self, interaction: discord.Interaction):
        """Placeholder for the fame board command."""
        description = """
### 📈 Top henehoes
> **1.** <@123456789012345678> ` +42 `
> **2.** <@234567890123456789> ` +29 `
> **3.** <@345678901234567890> ` +12 `
> **4.** <@123456789012345678> ` +8 `
> **5.** <@234567890123456789> ` +6 `

### 📉 Top scammers
> **1.** <@456789012345678901> ` -29 `
> **2.** <@567890123456789012> ` -12 `
> **3.** <@678901234567890123> ` -4 `
> **4.** <@456789012345678901> ` -4 `
> **5.** <@567890123456789012> ` -3 `

### 🤝 Top fame sellers
> **1.** <@789012345678901234> gave out **55** fame
> **2.** <@890123456789012345> gave out **40** fame
> **3.** <@901234567890123456> gave out **32** fame
> **4.** <@456789012345678901> gave out **10** fame
> **5.** <@567890123456789012> gave out **5** fame
"""

        embed = discord.Embed(
            title="Aqua Fame Report for Oct 31 - Nov 07",
            description=description,
            color=0x00FFFF,
        )
        embed.set_image(
            url="https://media.discordapp.net/attachments/1560956010074480730/1567828856189223053/image.png?ex=6af0e5a8&is=6aef9428&hm=3acfce7af3b1c8d84c2d590632d2058b65a4d674114e55fef7c94cdea5082502&=&format=webp&quality=lossless&width=512&height=289"
        )

        await interaction.response.send_message(embed=embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(FameCog(bot))
