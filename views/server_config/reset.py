import logging
from collections.abc import Awaitable, Callable
from typing import Any

import discord

from data.server_config.models import ServerConfig
from services.context import GuildContext
from services.server_config.actions import reset_server_config
from services.server_config.daily_levelup import reset_daily_levelup_config
from services.server_config.errors import ServerConfigError
from services.server_config.guild_roster_watch import reset_guild_roster_watch_config
from utils.interactions import send_ephemeral_notice
from views.context import ViewContext, ViewContextMixin
from views.formatting import sanitize_db_error_message
from views.interaction_auth import authorize_caller_interaction, defer_and_authorize_admin_interaction
from views.server_config.daily_levelup_formatting import (
    DAILY_LEVELUP_SAVE_ERROR,
    build_daily_levelup_config_embed,
)
from views.server_config.formatting import (
    SERVER_CONFIG_RESET_TIMEOUT_SECONDS,
    SERVER_CONFIG_SAVE_ERROR,
    build_server_config_embed,
    format_server_config_error_message,
)
from views.server_config.guild_roster_watch_formatting import (
    GUILD_ROSTER_WATCH_SAVE_ERROR,
    build_guild_roster_watch_config_embed,
)

logger = logging.getLogger(__name__)


class _ConfirmResetButton(discord.ui.Button["_BaseConfigResetConfirmView"]):
    """Danger button that runs the view's reset action after admin authorization."""

    def __init__(self) -> None:
        super().__init__(label="Confirm Reset", style=discord.ButtonStyle.danger)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        if not await defer_and_authorize_admin_interaction(
            interaction=interaction,
            author_id=view.author_id,
        ):
            return

        ctx = view.sync_guild_context(interaction=interaction)
        try:
            reset_result = await view._execute_reset(ctx=ctx, interaction=interaction)
        except ServerConfigError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_server_config_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to reset %s for server %s", view._log_label, ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=view._save_error_message),
            )
            return

        view.disable_all()
        view.stop()
        confirmed_embed = view._build_confirmed_embed(ctx=ctx, reset_result=reset_result)
        if interaction.response.is_done() is True:
            await interaction.edit_original_response(embed=confirmed_embed, view=view)
        else:
            await interaction.response.edit_message(embed=confirmed_embed, view=view)
        await view._invoke_on_confirmed(reset_result=reset_result)


class _CancelResetButton(discord.ui.Button["_BaseConfigResetConfirmView"]):
    """Secondary button that cancels the reset confirmation without modifying settings."""

    def __init__(self) -> None:
        super().__init__(label="Cancel", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
        ):
            return

        view.disable_all()
        view.stop()
        cancelled_embed = discord.Embed(
            title="Reset Cancelled",
            description=view._cancelled_description,
            color=view._prompt_color,
        )
        await interaction.response.edit_message(embed=cancelled_embed, view=view)


class _BaseConfigResetConfirmView(ViewContextMixin, discord.ui.View):
    """Shared Confirm/Cancel reset confirmation view with timeout and error handling."""

    _cancelled_description: str = "No changes were made."
    _save_error_message: str = SERVER_CONFIG_SAVE_ERROR
    _log_label: str = "configuration"

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        timeout: float = SERVER_CONFIG_RESET_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.message: discord.Message | None = None
        self.confirm_button = _ConfirmResetButton()
        self.cancel_button = _CancelResetButton()
        self.add_item(self.confirm_button)
        self.add_item(self.cancel_button)

    @property
    def _prompt_color(self) -> int:
        return self.embed_color

    async def _execute_reset(self, *, ctx: GuildContext, interaction: discord.Interaction) -> Any:
        raise NotImplementedError

    def _build_confirmed_embed(self, *, ctx: GuildContext, reset_result: Any) -> discord.Embed:
        raise NotImplementedError

    async def _invoke_on_confirmed(self, *, reset_result: Any) -> None:
        return None

    def disable_all(self) -> None:
        """Disables both confirmation buttons."""
        self.confirm_button.disabled = True
        self.cancel_button.disabled = True

    async def on_timeout(self) -> None:
        self.disable_all()
        if self.message is None:
            return
        timeout_embed = discord.Embed(
            title="Reset Timed Out",
            description="Reset confirmation timed out. No changes were made.",
            color=self._prompt_color,
        )
        try:
            await self.message.edit(embed=timeout_embed, view=self)
        except (discord.NotFound, discord.HTTPException):
            logger.debug(
                "Could not edit timed-out %s reset confirmation message %s",
                self._log_label,
                getattr(self.message, "id", None),
            )


class ServerConfigResetConfirmView(_BaseConfigResetConfirmView):
    """Confirmation view with Confirm Reset and Cancel buttons for wiping core server configuration."""

    _cancelled_description = "No changes were made to the server configuration."
    _save_error_message = SERVER_CONFIG_SAVE_ERROR
    _log_label = "server config"

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        config: ServerConfig,
        on_confirmed: Callable[[ServerConfig], Awaitable[None]] | None = None,
        timeout: float = SERVER_CONFIG_RESET_TIMEOUT_SECONDS,
    ):
        super().__init__(view_ctx=view_ctx, timeout=timeout)
        self.config = config
        self.on_confirmed = on_confirmed

    @property
    def _prompt_color(self) -> int:
        return self.config.embed_color.hex_value

    async def _execute_reset(self, *, ctx: GuildContext, interaction: discord.Interaction) -> ServerConfig:
        return await reset_server_config(ctx=ctx, actor=interaction.user)

    def _build_confirmed_embed(self, *, ctx: GuildContext, reset_result: ServerConfig) -> discord.Embed:
        return build_server_config_embed(
            config=reset_result,
            guild=ctx.guild,
            title="Server Configuration Reset",
            description="Core server settings have been reset to defaults.",
        )

    async def _invoke_on_confirmed(self, *, reset_result: ServerConfig) -> None:
        if self.on_confirmed is not None:
            await self.on_confirmed(reset_result)


class DailyLevelupResetConfirmView(_BaseConfigResetConfirmView):
    """Confirmation view with Confirm Reset and Cancel buttons for clearing daily level-up settings."""

    _cancelled_description = "No changes were made to the daily level-up settings."
    _save_error_message = DAILY_LEVELUP_SAVE_ERROR
    _log_label = "daily level-up config"

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        on_confirmed: Callable[[], Awaitable[None]] | None = None,
        timeout: float = SERVER_CONFIG_RESET_TIMEOUT_SECONDS,
    ):
        super().__init__(view_ctx=view_ctx, timeout=timeout)
        self.on_confirmed = on_confirmed

    async def _execute_reset(self, *, ctx: GuildContext, interaction: discord.Interaction) -> None:
        await reset_daily_levelup_config(ctx=ctx)

    def _build_confirmed_embed(self, *, ctx: GuildContext, reset_result: None) -> discord.Embed:
        return build_daily_levelup_config_embed(
            config=None,
            guild=ctx.guild,
            embed_color=self.embed_color,
            title="Daily Level-Up Settings Reset",
            description="Daily level-up settings have been cleared and announcements are now disabled.",
        )

    async def _invoke_on_confirmed(self, *, reset_result: None) -> None:
        if self.on_confirmed is not None:
            await self.on_confirmed()


class GuildRosterWatchResetConfirmView(_BaseConfigResetConfirmView):
    """Confirmation view with Confirm Reset and Cancel buttons for clearing guild roster watch settings."""

    _cancelled_description = "No changes were made to the guild roster watch settings."
    _save_error_message = GUILD_ROSTER_WATCH_SAVE_ERROR
    _log_label = "guild roster watch config"

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        on_confirmed: Callable[[], Awaitable[None]] | None = None,
        timeout: float = SERVER_CONFIG_RESET_TIMEOUT_SECONDS,
    ):
        super().__init__(view_ctx=view_ctx, timeout=timeout)
        self.on_confirmed = on_confirmed

    async def _execute_reset(self, *, ctx: GuildContext, interaction: discord.Interaction) -> None:
        await reset_guild_roster_watch_config(ctx=ctx)

    def _build_confirmed_embed(self, *, ctx: GuildContext, reset_result: None) -> discord.Embed:
        return build_guild_roster_watch_config_embed(
            config=None,
            embed_color=self.embed_color,
            title="Guild Roster Watch Settings Reset",
            description="Guild roster watch settings have been cleared and daily departure checks are now disabled.",
        )

    async def _invoke_on_confirmed(self, *, reset_result: None) -> None:
        if self.on_confirmed is not None:
            await self.on_confirmed()
