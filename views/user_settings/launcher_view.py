import logging

import discord

from services.user_settings.actions import load_user_settings
from utils.constants import GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    ViewContext,
    ViewContextMixin,
    authorize_caller_interaction,
    safe_edit_layout_view,
    sanitize_db_error_message,
)
from views.user_settings.formatting import USER_SETTINGS_LAUNCHER_TIMEOUT_SECONDS
from views.user_settings.settings_view import UserSettingsView

logger = logging.getLogger(__name__)


class _OpenSettingsButton(discord.ui.Button["UserSettingsLauncherView"]):
    def __init__(self) -> None:
        super().__init__(label="Open Settings", style=discord.ButtonStyle.primary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        if view.message is None and interaction.message is not None:
            view.message = interaction.message

        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        try:
            snapshot = await load_user_settings(user=interaction.user, use_cache=False)
        except Exception as err:
            logger.exception("Failed to load user settings launcher for user %s", interaction.user.id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        refreshed_ctx = view.view_ctx.with_interaction(interaction=interaction)
        settings_view = UserSettingsView(
            view_ctx=refreshed_ctx,
            snapshot=snapshot,
            is_ephemeral=True,
            interaction=interaction,
        )
        await interaction.response.send_message(
            view=settings_view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class UserSettingsLauncherView(ViewContextMixin, discord.ui.LayoutView):
    """Privacy-first public launcher card opening an ephemeral `UserSettingsView` for the caller."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        timeout: float = USER_SETTINGS_LAUNCHER_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.message: discord.Message | None = None

        self.open_button = _OpenSettingsButton()
        self.container: discord.ui.Container
        self.render_launcher_layout()

    def render_launcher_layout(
        self,
        *,
        title: str = "User Settings",
        body: str = "Click **Open Settings** below to view and edit your personal settings privately.",
    ) -> None:
        """Builds the privacy-first launcher container and mounts it on this LayoutView."""
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(f"## {title}\n{body}"),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(self.open_button),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def disable_all(self) -> None:
        self.open_button.disabled = True

    async def on_timeout(self) -> None:
        self.disable_all()
        self.render_launcher_layout(
            title="User Settings (Timed Out)",
            body="This launcher timed out. Run the command again to open your settings.",
        )
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=False,
            message=self.message,
            interaction=None,
            context_label="user settings launcher",
        )
