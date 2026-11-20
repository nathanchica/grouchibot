import asyncio
import logging
from collections.abc import Awaitable, Callable

import discord
from discord import app_commands
from discord.ext import commands

from db import (
    DEFAULT_EMBED_COLOR,
    FameResult,
    get_server_config,
    get_user_fame_profile,
    modify_user_fame,
    set_user_fame_as_admin,
)
from utils.perms import is_server_admin
from views.fame import (
    FAME_EMBED_COLOR,
    GENERIC_FAME_ERROR,
    MAX_FAME_MESSAGE_LENGTH,
    FameActionView,
    format_action_headline,
)

logger = logging.getLogger(__name__)

ADMIN_PERMISSION_ERROR = "You do not have permission to use this command."


@app_commands.guild_only()
class FameCog(commands.GroupCog, group_name="fame", group_description="Fame related commands"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def _validate_guild(self, interaction: discord.Interaction) -> bool:
        """Validates that the interaction occurred within a server."""
        if not interaction.guild:
            await interaction.response.send_message(
                "This command can only be used within a server.",
                ephemeral=True,
            )
            return False
        return True

    async def _validate_target(
        self,
        *,
        interaction: discord.Interaction,
        user: discord.Member,
        allow_self: bool = False,
        action: str = "raise",
    ) -> bool:
        """Validates interaction guild, target member, and self-action permissions."""
        if not await self._validate_guild(interaction):
            return False

        if not allow_self and user.id == interaction.user.id:
            await interaction.response.send_message(
                f"You cannot {action} your own fame!",
                ephemeral=True,
            )
            return False

        if user.bot:
            await interaction.response.send_message(
                f"You cannot {action} fame for a bot!",
                ephemeral=True,
            )
            return False

        return True

    async def _get_embed_color(self, *, interaction: discord.Interaction) -> int:
        """Returns the configured embed hex color for the interaction's server, or the default color."""
        if interaction.guild is None or self.bot.db is None:
            return DEFAULT_EMBED_COLOR.hex_value
        try:
            config = await get_server_config(db=self.bot.db, server_id=str(interaction.guild.id))
            return config.embed_color.hex_value
        except Exception:
            logger.warning(
                "Failed to load server config embed color for server %s; using default",
                interaction.guild.id,
                exc_info=True,
            )
            return DEFAULT_EMBED_COLOR.hex_value

    async def _authorize_admin(self, *, interaction: discord.Interaction) -> tuple[str | None, int | None]:
        """Loads server config and verifies the user is authorized for admin fame actions.

        Returns `(error_message, embed_color)`. When `error_message` is None, authorization succeeded.
        """
        config = await get_server_config(db=self.bot.db, server_id=str(interaction.guild.id))
        if not is_server_admin(user=interaction.user, admin_role_ids=config.admin_role_ids):
            return ADMIN_PERMISSION_ERROR, None
        return None, config.embed_color.hex_value

    @staticmethod
    def _create_action_embed(
        *,
        actor: discord.User | discord.Member,
        target: discord.Member,
        action_past: str,
        new_total: int,
        embed_color: int = FAME_EMBED_COLOR,
    ) -> discord.Embed:
        """Constructs an embed notification for admin fame updates."""
        headline = format_action_headline(actor=actor, target=target, action_past=action_past)
        embed = discord.Embed(
            description=f"{headline}\n\n**{target.display_name}**'s fame level is now `{new_total}`.",
            color=embed_color,
        )
        embed.set_thumbnail(url=target.display_avatar.url)
        return embed

    async def _send_ephemeral_followup_error(self, interaction: discord.Interaction, message: str):
        """Deletes the deferred public thinking placeholder and sends an ephemeral error followup."""
        try:
            await interaction.delete_original_response()
        except discord.NotFound:
            pass
        except discord.HTTPException as err:
            logger.warning(
                "Failed to delete deferred response (status=%s); skipping followup to keep error private",
                err.status,
            )
            return
        await interaction.followup.send(message, ephemeral=True)

    async def _send_action_result(
        self,
        *,
        interaction: discord.Interaction,
        target: discord.Member,
        result: FameResult,
        action_past: str,
        action: str | None = None,
        delta: int | None = None,
        message: str | None = None,
        embed_color: int | None = None,
    ):
        """Sends a public followup on success, or deletes the thinking state and sends an ephemeral failure."""
        if not result.success:
            await self._send_ephemeral_followup_error(interaction, result.message)
            return

        resolved_color = (
            embed_color if embed_color is not None else await self._get_embed_color(interaction=interaction)
        )

        if action is None or delta is None:
            embed = self._create_action_embed(
                actor=interaction.user,
                target=target,
                action_past=action_past,
                new_total=result.new_total,
                embed_color=resolved_color,
            )
            await interaction.followup.send(embed=embed)
            return

        view = FameActionView(
            db=self.bot.db,
            actor=interaction.user,
            target=target,
            action=action,
            action_past=action_past,
            delta=delta,
            message=message,
            embed_color=resolved_color,
        )
        allowed_mentions = discord.AllowedMentions(
            everyone=False,
            roles=False,
            users=[interaction.user, target],
        )
        view.message = await interaction.followup.send(view=view, allowed_mentions=allowed_mentions)

    async def _execute_deferred_fame_action(
        self,
        *,
        interaction: discord.Interaction,
        target: discord.Member,
        action_past: str,
        operation: Callable[[], Awaitable[FameResult]],
        action: str | None = None,
        delta: int | None = None,
        message: str | None = None,
        require_admin: bool = False,
    ):
        """Defers publicly, runs a fame DB operation, and handles unexpected errors cleanly."""
        await interaction.response.defer()

        embed_color: int | None = None
        try:
            if require_admin:
                auth_error, embed_color = await self._authorize_admin(interaction=interaction)
                if auth_error is not None:
                    result = FameResult(success=False, new_total=0, message=auth_error)
                else:
                    result = await operation()
            else:
                result = await operation()
        except Exception:
            logger.exception("Failed to %s fame for user %s", action_past, target.id)
            await self._send_ephemeral_followup_error(
                interaction,
                GENERIC_FAME_ERROR,
            )
            return

        await self._send_action_result(
            interaction=interaction,
            target=target,
            result=result,
            action_past=action_past,
            action=action,
            delta=delta,
            message=message,
            embed_color=embed_color,
        )

    async def _adjust_fame(
        self,
        *,
        interaction: discord.Interaction,
        user: discord.Member,
        delta: int,
        action: str,
        action_past: str,
        message: str | None = None,
    ):
        """Helper to process standard fame adjustments (+1 raise, -1 drop)."""
        if not await self._validate_target(interaction=interaction, user=user, allow_self=False, action=action):
            return

        normalized_message = message.strip() if message is not None else None
        if normalized_message == "":
            normalized_message = None
        if normalized_message is not None and len(normalized_message) > MAX_FAME_MESSAGE_LENGTH:
            await interaction.response.send_message(
                f"Message must be {MAX_FAME_MESSAGE_LENGTH} characters or fewer.",
                ephemeral=True,
            )
            return

        await self._execute_deferred_fame_action(
            interaction=interaction,
            target=user,
            action_past=action_past,
            operation=lambda: modify_user_fame(
                db=self.bot.db,
                server_id=str(interaction.guild.id),
                giver_id=str(interaction.user.id),
                receiver_id=str(user.id),
                amount=delta,
            ),
            action=action,
            delta=delta,
            message=normalized_message,
        )

    @app_commands.command(name="raise", description="Raise a user's fame level by 1")
    @app_commands.describe(
        user="The server member to give fame to",
        message=f"Optional message to include (max {MAX_FAME_MESSAGE_LENGTH} characters)",
    )
    async def raise_fame(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        *,
        message: app_commands.Range[str, 1, MAX_FAME_MESSAGE_LENGTH] | None = None,
    ):
        """Increments the target user's fame level by 1 (once per user per UTC day)."""
        await self._adjust_fame(
            interaction=interaction,
            user=user,
            delta=1,
            action="raise",
            action_past="raised",
            message=message,
        )

    @app_commands.command(name="drop", description="Decrease a user's fame level by 1")
    @app_commands.describe(
        user="The server member to drop fame for",
        message=f"Optional message to include (max {MAX_FAME_MESSAGE_LENGTH} characters)",
    )
    async def drop_fame(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        *,
        message: app_commands.Range[str, 1, MAX_FAME_MESSAGE_LENGTH] | None = None,
    ):
        """Decrements the target user's fame level by 1 (once per user per UTC day)."""
        await self._adjust_fame(
            interaction=interaction,
            user=user,
            delta=-1,
            action="drop",
            action_past="dropped",
            message=message,
        )

    @app_commands.command(name="set", description="(Admin only) Set a user's fame level to a specified value")
    @app_commands.describe(user="The server member to set fame for", value="The fame level to set")
    async def set_fame(self, interaction: discord.Interaction, *, user: discord.Member, value: int):
        """Overwrites the target user's fame level to a specified value."""
        if not await self._validate_target(interaction=interaction, user=user, allow_self=True, action="set"):
            return

        await self._execute_deferred_fame_action(
            interaction=interaction,
            target=user,
            action_past="set",
            require_admin=True,
            operation=lambda: set_user_fame_as_admin(
                db=self.bot.db,
                server_id=str(interaction.guild.id),
                setter_id=str(interaction.user.id),
                target_id=str(user.id),
                new_fame=value,
            ),
        )

    @app_commands.command(name="check", description="Check a user's fame level")
    @app_commands.describe(user="The server member to check (defaults to yourself)")
    async def check_fame(
        self,
        interaction: discord.Interaction,
        user: discord.Member | None = None,
    ):
        """Displays the fame level of a server member."""
        if not await self._validate_guild(interaction):
            return

        target = user or interaction.user
        profile, embed_color = await asyncio.gather(
            get_user_fame_profile(
                db=self.bot.db,
                server_id=str(interaction.guild.id),
                user_id=str(target.id),
            ),
            self._get_embed_color(interaction=interaction),
        )

        formatted_fame = str(profile.total_fame)
        embed = discord.Embed(
            title=target.display_name,
            url=f"https://discord.com/users/{target.id}",
            color=embed_color,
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

        embed_color = await self._get_embed_color(interaction=interaction)
        embed = discord.Embed(
            title="Aqua Fame Report for Oct 31 - Nov 07",
            description=description,
            color=embed_color,
        )
        embed.set_image(
            url="https://media.discordapp.net/attachments/1560956010074480730/1567828856189223053/image.png?ex=6af0e5a8&is=6aef9428&hm=3acfce7af3b1c8d84c2d590632d2058b65a4d674114e55fef7c94cdea5082502&=&format=webp&quality=lossless&width=512&height=289"
        )

        await interaction.response.send_message(embed=embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(FameCog(bot))
