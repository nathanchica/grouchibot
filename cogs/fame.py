import contextlib

import discord
from discord import app_commands
from discord.ext import commands

from db import FameResult, get_user_fame_profile, modify_user_fame, set_user_fame_as_admin


class FameCog(commands.GroupCog, group_name="fame", group_description="Fame related commands"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def _get_guild_db(self, interaction: discord.Interaction):
        """Validates interaction guild and database connection."""
        if not interaction.guild:
            await interaction.response.send_message(
                "❌ This command can only be used within a server.",
                ephemeral=True,
            )
            return None

        db = getattr(self.bot, "db", None)
        if db is None:
            await interaction.response.send_message(
                "⚠️ Database is not connected. Please ensure MongoDB is configured.",
                ephemeral=True,
            )
            return None

        return db

    async def _validate_target(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        allow_self: bool = False,
        action: str = "raise",
    ):
        """Validates target member, self-action permissions, and database connection."""
        db = await self._get_guild_db(interaction)
        if db is None:
            return None

        if not allow_self and user.id == interaction.user.id:
            await interaction.response.send_message(
                f"❌ You cannot {action} your own fame!",
                ephemeral=True,
            )
            return None

        if user.bot:
            action_phrase = "give fame to" if action == "raise" else f"{action} fame for"
            await interaction.response.send_message(
                f"❌ You cannot {action_phrase} a bot!",
                ephemeral=True,
            )
            return None

        return db

    @staticmethod
    def _create_action_embed(
        actor: discord.User | discord.Member,
        target: discord.Member,
        action_past: str,
        new_total: int,
    ) -> discord.Embed:
        """Constructs a consistent fame action notification embed."""
        formatted_fame = str(new_total)
        embed = discord.Embed(
            title=f"Fame {action_past}!",
            description=(
                f"{actor.mention} has {action_past} {target.mention}'s level of fame!\n\n"
                f"**{target.display_name}**'s fame is now `{formatted_fame}`."
            ),
            color=0x00FFFF,
        )
        embed.set_thumbnail(url=target.display_avatar.url)
        return embed

    async def _send_action_result(
        self,
        interaction: discord.Interaction,
        target: discord.Member,
        result: FameResult,
        action_past: str,
    ):
        """Sends an ephemeral followup on failure or publishes a public channel notification on success."""
        if not result.success:
            await interaction.followup.send(
                f"❌ {result.message}",
                ephemeral=True,
            )
            return

        embed = self._create_action_embed(
            actor=interaction.user,
            target=target,
            action_past=action_past,
            new_total=result.new_total,
        )

        # Publish the notification to the channel so the whole server sees the update
        if interaction.channel and hasattr(interaction.channel, "send"):
            await interaction.channel.send(embed=embed)
        else:
            await interaction.followup.send(embed=embed)

        # Clean up the ephemeral "thinking..." state for the invoking user
        with contextlib.suppress(discord.HTTPException):
            await interaction.delete_original_response()

    async def _adjust_fame(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        delta: int,
        action: str,
        action_past: str,
    ):
        """Helper to process standard fame adjustments (+1 raise, -1 drop)."""
        db = await self._validate_target(interaction, user, allow_self=False, action=action)
        if db is None:
            return

        # Defer ephemerally so failure responses remain private while satisfying the 3s deadline
        await interaction.response.defer(ephemeral=True)

        result = await modify_user_fame(
            db=db,
            server_id=str(interaction.guild.id),
            giver_id=str(interaction.user.id),
            receiver_id=str(user.id),
            amount=delta,
        )

        await self._send_action_result(interaction, user, result, action_past)

    @app_commands.command(name="raise", description="Raise a user's fame level by 1")
    @app_commands.describe(user="The server member to give fame to")
    async def raise_fame(self, interaction: discord.Interaction, user: discord.Member):
        """Increments the target user's fame level by 1 (once per user per UTC day)."""
        await self._adjust_fame(interaction, user, delta=1, action="raise", action_past="raised")

    @app_commands.command(name="drop", description="Decrease a user's fame level by 1")
    @app_commands.describe(user="The server member to drop fame for")
    async def drop_fame(self, interaction: discord.Interaction, user: discord.Member):
        """Decrements the target user's fame level by 1 (once per user per UTC day)."""
        await self._adjust_fame(interaction, user, delta=-1, action="drop", action_past="dropped")

    @app_commands.command(name="set", description="Set a user's fame level to a specified value")
    @app_commands.describe(user="The server member to set fame for", value="The fame level to set")
    async def set_fame(self, interaction: discord.Interaction, user: discord.Member, value: int):
        """Overwrites the target user's fame level to a specified value."""
        # NOTE: Available to everyone for now; will be restricted to admin role in the future.
        db = await self._validate_target(interaction, user, allow_self=True, action="set")
        if db is None:
            return

        # Defer ephemerally so failure responses remain private while satisfying the 3s deadline
        await interaction.response.defer(ephemeral=True)

        result = await set_user_fame_as_admin(
            db=db,
            server_id=str(interaction.guild.id),
            setter_id=str(interaction.user.id),
            target_id=str(user.id),
            new_fame=value,
        )

        await self._send_action_result(interaction, user, result, action_past="set")

    @app_commands.command(name="check", description="Check a user's fame level")
    @app_commands.describe(user="The server member to check (defaults to yourself)")
    async def check_fame(
        self,
        interaction: discord.Interaction,
        user: discord.Member | None = None,
    ):
        """Displays the fame level of a server member without altering database records."""
        db = await self._get_guild_db(interaction)
        if db is None:
            return

        target = user or interaction.user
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
