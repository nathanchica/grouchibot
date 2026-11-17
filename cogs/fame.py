import logging
import time
from collections.abc import Awaitable, Callable

import discord
from discord import app_commands
from discord.ext import commands
from motor.motor_asyncio import AsyncIOMotorDatabase

from db import FameResult, get_user_fame_profile, modify_user_fame, set_user_fame_as_admin

logger = logging.getLogger(__name__)

FAME_EMBED_COLOR = 0x00FFFF
FAME_ACTION_BUTTON_TIMEOUT = 300.0
FAME_ACTION_PROMPT = "-# Join in:"
GENERIC_FAME_ERROR = "Something went wrong while updating fame. Please try again later."

_BUTTON_CONFIG: dict[str, tuple[str, discord.ButtonStyle]] = {
    "raise": ("Raise fame", discord.ButtonStyle.success),
    "drop": ("Drop fame", discord.ButtonStyle.danger),
}


def _format_action_headline(
    actor: discord.User | discord.Member,
    target: discord.Member,
    action_past: str,
) -> str:
    """Formats the shared fame action headline used in embeds and layout cards."""
    return f"{actor.mention} has {action_past} {target.mention}'s level of fame!"


class FameActionView(discord.ui.LayoutView):
    """Temporary Components V2 card allowing other users to repeat a raise/drop fame action for 5 minutes."""

    def __init__(
        self,
        db: AsyncIOMotorDatabase,
        actor: discord.User | discord.Member,
        target: discord.Member,
        action: str,
        action_past: str,
        delta: int,
        timeout: float = FAME_ACTION_BUTTON_TIMEOUT,
    ):
        if action not in _BUTTON_CONFIG:
            raise ValueError(f"Unsupported fame button action: {action!r}")

        super().__init__(timeout=timeout)
        self.db = db
        self.target_id = target.id
        self.action = action
        self.delta = delta
        self._deadline = time.monotonic() + timeout
        self.message: discord.Message | discord.WebhookMessage | None = None

        label, style = _BUTTON_CONFIG[action]
        self.action_button = discord.ui.Button(label=label, style=style)
        self.action_button.callback = self._on_action_button_click

        self.text_display = discord.ui.TextDisplay(_format_action_headline(actor, target, action_past))
        self.prompt_display = discord.ui.TextDisplay(FAME_ACTION_PROMPT)
        self.container = discord.ui.Container(
            self.text_display,
            discord.ui.Separator(visible=False, spacing=discord.SeparatorSpacing.small),
            self.prompt_display,
            discord.ui.ActionRow(self.action_button),
            accent_color=FAME_EMBED_COLOR,
        )
        self.add_item(self.container)

    async def _disable_button_on_message(self) -> None:
        """Disables the action button and updates the original message if available."""
        self.action_button.disabled = True
        if self.message is None:
            return
        try:
            await self.message.edit(view=self)
        except discord.NotFound:
            logger.debug("Fame message %s was deleted before button timeout edit", getattr(self.message, "id", None))
        except discord.HTTPException as err:
            logger.warning("Failed to disable expired fame button (status=%s)", err.status)

    async def on_timeout(self) -> None:
        """Disables the button once the 5-minute window elapses."""
        await self._disable_button_on_message()

    async def _on_action_button_click(self, interaction: discord.Interaction) -> None:
        """Handles another user clicking the button to raise or drop the target's fame."""
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            self.stop()
            await interaction.response.send_message(
                "This fame button has expired.",
                ephemeral=True,
            )
            if not self.action_button.disabled:
                await self._disable_button_on_message()
            return

        # Keep the timeout pinned to the original 5-minute message deadline instead of resetting on each click.
        self.timeout = remaining

        if not interaction.guild:
            await interaction.response.send_message(
                "This button can only be used within a server.",
                ephemeral=True,
            )
            return

        if interaction.user.id == self.target_id:
            await interaction.response.send_message(
                f"You cannot {self.action} your own fame!",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        try:
            result = await modify_user_fame(
                db=self.db,
                server_id=str(interaction.guild.id),
                giver_id=str(interaction.user.id),
                receiver_id=str(self.target_id),
                amount=self.delta,
            )
        except Exception:
            logger.exception("Failed to %s fame for user %s via button", self.action, self.target_id)
            await interaction.followup.send(GENERIC_FAME_ERROR, ephemeral=True)
            return

        await interaction.followup.send(result.message, ephemeral=True)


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

    @staticmethod
    def _create_action_embed(
        actor: discord.User | discord.Member,
        target: discord.Member,
        action_past: str,
        new_total: int,
    ) -> discord.Embed:
        """Constructs an embed notification for admin fame updates."""
        headline = _format_action_headline(actor, target, action_past)
        embed = discord.Embed(
            description=f"{headline}\n\n**{target.display_name}**'s fame level is now `{new_total}`.",
            color=FAME_EMBED_COLOR,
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
        interaction: discord.Interaction,
        target: discord.Member,
        result: FameResult,
        action_past: str,
        action: str | None = None,
        delta: int | None = None,
    ):
        """Sends a public followup on success, or deletes the thinking state and sends an ephemeral failure."""
        if not result.success:
            await self._send_ephemeral_followup_error(interaction, result.message)
            return

        if action is None or delta is None:
            embed = self._create_action_embed(
                actor=interaction.user,
                target=target,
                action_past=action_past,
                new_total=result.new_total,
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
        )
        view.message = await interaction.followup.send(view=view)

    async def _execute_deferred_fame_action(
        self,
        interaction: discord.Interaction,
        target: discord.Member,
        action_past: str,
        operation: Callable[[], Awaitable[FameResult]],
        action: str | None = None,
        delta: int | None = None,
    ):
        """Defers publicly, runs a fame DB operation, and handles unexpected errors cleanly."""
        await interaction.response.defer()

        try:
            result = await operation()
        except Exception:
            logger.exception("Failed to %s fame for user %s", action_past, target.id)
            await self._send_ephemeral_followup_error(
                interaction,
                GENERIC_FAME_ERROR,
            )
            return

        await self._send_action_result(
            interaction,
            target,
            result,
            action_past,
            action=action,
            delta=delta,
        )

    async def _adjust_fame(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        delta: int,
        action: str,
        action_past: str,
    ):
        """Helper to process standard fame adjustments (+1 raise, -1 drop)."""
        if not await self._validate_target(interaction, user, allow_self=False, action=action):
            return

        await self._execute_deferred_fame_action(
            interaction,
            user,
            action_past,
            lambda: modify_user_fame(
                db=self.bot.db,
                server_id=str(interaction.guild.id),
                giver_id=str(interaction.user.id),
                receiver_id=str(user.id),
                amount=delta,
            ),
            action=action,
            delta=delta,
        )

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

    @app_commands.command(name="set", description="(Admin only) Set a user's fame level to a specified value")
    @app_commands.describe(user="The server member to set fame for", value="The fame level to set")
    async def set_fame(self, interaction: discord.Interaction, user: discord.Member, value: int):
        """Overwrites the target user's fame level to a specified value."""
        # NOTE: Available to everyone for now; will be restricted to admin role in the future.
        if not await self._validate_target(interaction, user, allow_self=True, action="set"):
            return

        await self._execute_deferred_fame_action(
            interaction,
            user,
            "set",
            lambda: set_user_fame_as_admin(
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
        profile = await get_user_fame_profile(
            db=self.bot.db,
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
