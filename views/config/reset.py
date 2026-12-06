import logging
from collections.abc import Awaitable, Callable

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.models import ServerConfig
from services.config.actions import reset_server_config
from services.config.errors import ConfigError
from utils.interactions import send_ephemeral_notice
from views.common import authorize_admin_interaction, authorize_caller_interaction, sanitize_db_error_message
from views.config.formatting import (
    CONFIG_RESET_TIMEOUT_SECONDS,
    CONFIG_SAVE_ERROR,
    build_config_embed,
    format_config_error_message,
)

logger = logging.getLogger(__name__)


class _ConfirmResetButton(discord.ui.Button["ConfigResetConfirmView"]):
    def __init__(self) -> None:
        super().__init__(label="Confirm Reset", style=discord.ButtonStyle.danger)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        if not await authorize_admin_interaction(
            interaction=interaction,
            author_id=view.author_id,
            db=view.db,
        ):
            return

        try:
            updated_config = await reset_server_config(
                db=view.db,
                guild_id=interaction.guild.id,
                actor=interaction.user,
            )
        except ConfigError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_config_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to reset server config for server %s", interaction.guild.id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=CONFIG_SAVE_ERROR),
            )
            return

        view.disable_all()
        view.stop()
        confirmed_embed = build_config_embed(
            config=updated_config,
            guild=interaction.guild,
            title="Server Configuration Reset",
            description="All server settings have been reset to defaults.",
        )
        await interaction.response.edit_message(embed=confirmed_embed, view=view)
        if view.on_confirmed is not None:
            await view.on_confirmed(updated_config)


class _CancelResetButton(discord.ui.Button["ConfigResetConfirmView"]):
    def __init__(self) -> None:
        super().__init__(label="Cancel", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            db=view.db,
        ):
            return

        view.disable_all()
        view.stop()
        cancelled_embed = discord.Embed(
            title="Reset Cancelled",
            description="No changes were made to the server configuration.",
            color=view.config.embed_color.hex_value,
        )
        await interaction.response.edit_message(embed=cancelled_embed, view=view)


class ConfigResetConfirmView(discord.ui.View):
    """Confirmation view with Confirm Reset and Cancel buttons for wiping server configuration."""

    def __init__(
        self,
        *,
        db: AsyncIOMotorDatabase,
        author_id: int,
        config: ServerConfig,
        guild: discord.Guild | None = None,
        on_confirmed: Callable[[ServerConfig], Awaitable[None]] | None = None,
        timeout: float = CONFIG_RESET_TIMEOUT_SECONDS,
    ):
        super().__init__(timeout=timeout)
        self.db = db
        self.author_id = author_id
        self.config = config
        self.guild = guild
        self.on_confirmed = on_confirmed
        self.message: discord.Message | None = None
        self.confirm_button = _ConfirmResetButton()
        self.cancel_button = _CancelResetButton()
        self.add_item(self.confirm_button)
        self.add_item(self.cancel_button)

    def disable_all(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button | discord.ui.Select | discord.ui.RoleSelect):
                child.disabled = True

    async def on_timeout(self) -> None:
        self.disable_all()
        if self.message is None:
            return
        timeout_embed = discord.Embed(
            title="Reset Timed Out",
            description="Reset confirmation timed out. No changes were made.",
            color=self.config.embed_color.hex_value,
        )
        try:
            await self.message.edit(embed=timeout_embed, view=self)
        except (discord.NotFound, discord.HTTPException):
            logger.debug("Could not edit timed-out reset confirmation message %s", getattr(self.message, "id", None))
