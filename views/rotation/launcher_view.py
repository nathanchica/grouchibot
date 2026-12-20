from collections.abc import Awaitable, Callable

import discord

from data.rotation.models import Rotation
from services.rotation.types import EditRotationResult, RotationId
from utils.interactions import send_deferred_ephemeral_notice
from utils.text import escape_discord_text
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    ViewContext,
    ViewContextMixin,
    authorize_caller_interaction,
    edit_view_from_interaction,
    safe_edit_layout_view,
)
from views.rotation.formatting.common import (
    ROTATION_NO_LONGER_EXISTS_ERROR,
    ROTATION_VIEW_TIMEOUT_SECONDS,
)
from views.rotation.formatting.notices import format_rotation_edited_message
from views.rotation.modals import EditRotationModal


class _OpenEditRotationModalButton(discord.ui.Button["RotationEditLauncherView"]):
    def __init__(self) -> None:
        super().__init__(label="Edit Rotation", style=discord.ButtonStyle.primary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        if not view.is_ephemeral and view.message is None and interaction.message is not None:
            view.message = interaction.message

        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        modal = EditRotationModal(
            rotation=view.rotation,
            author_id=view.author_id,
            on_success=view.handle_edit_submitted,
            on_rotation_deleted=view.handle_rotation_missing,
            response_mode="update_message",
        )
        await interaction.response.send_modal(modal)


class _CancelEditRotationLauncherButton(discord.ui.Button["RotationEditLauncherView"]):
    def __init__(self) -> None:
        super().__init__(label="Cancel", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        if not view.is_ephemeral and view.message is None and interaction.message is not None:
            view.message = interaction.message

        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        view.disable_all()
        view.stop()
        view.render_status_layout(
            title="Edit Cancelled",
            body="No changes were made to the rotation.",
        )
        await edit_view_from_interaction(interaction=interaction, view=view)


class RotationEditLauncherView(ViewContextMixin, discord.ui.LayoutView):
    """Caller-only ephemeral launcher card that opens the pre-filled `EditRotationModal`."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        rotation: Rotation,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        on_edit_submitted: Callable[[discord.Interaction, EditRotationResult], Awaitable[None]] | None = None,
        timeout: float = ROTATION_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        if rotation.id is None:
            raise ValueError("rotation.id is required for RotationEditLauncherView")
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.rotation = rotation
        self.rotation_id: RotationId = rotation.id
        self.is_ephemeral = is_ephemeral
        self.interaction = interaction
        self.on_edit_submitted = on_edit_submitted
        self.message: discord.Message | None = None

        self.edit_button = _OpenEditRotationModalButton()
        self.cancel_button = _CancelEditRotationLauncherButton()
        self.container: discord.ui.Container
        self.render_launcher_layout()

    def render_launcher_layout(self) -> None:
        """Builds and mounts the initial edit-launcher card."""
        escaped_alias = escape_discord_text(text=self.rotation.party.alias, escape_brackets=True)
        escaped_name = escape_discord_text(text=self.rotation.party.name, escape_brackets=True)
        prompt = (
            f"## [{escaped_alias}] Edit {escaped_name}\n"
            "Click **Edit Rotation** below to update this rotation's settings."
        )
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(prompt),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(self.edit_button, self.cancel_button),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def render_status_layout(self, *, title: str, body: str) -> None:
        """Replaces the launcher body with a terminal status notice and disabled controls."""
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(f"## {title}\n{body}"),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(self.edit_button, self.cancel_button),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    async def handle_edit_submitted(
        self,
        interaction: discord.Interaction,
        result: EditRotationResult,
    ) -> None:
        """Updates the launcher after a successful edit and forwards to any optional callback."""
        self.rotation = result.rotation
        self.disable_all()
        self.stop()
        self.render_status_layout(
            title="Rotation Updated",
            body=format_rotation_edited_message(result=result),
        )
        await edit_view_from_interaction(interaction=interaction, view=self)
        if self.on_edit_submitted is not None:
            await self.on_edit_submitted(interaction, result)

    async def handle_rotation_missing(self, interaction: discord.Interaction) -> None:
        """Handles the case where the target rotation was deleted before modal submission."""
        if not self.is_ephemeral and self.message is None and interaction.message is not None:
            self.message = interaction.message
        self.disable_all()
        self.stop()
        self.render_status_layout(
            title="Rotation Unavailable",
            body=ROTATION_NO_LONGER_EXISTS_ERROR,
        )
        await send_deferred_ephemeral_notice(
            interaction=interaction,
            message=ROTATION_NO_LONGER_EXISTS_ERROR,
        )
        await self._safe_edit_view()

    async def _safe_edit_view(self) -> None:
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="rotation edit launcher",
        )

    def disable_all(self) -> None:
        """Disables both launcher buttons."""
        self.edit_button.disabled = True
        self.cancel_button.disabled = True

    async def on_timeout(self) -> None:
        """Disables controls and marks the launcher as timed out."""
        self.disable_all()
        self.render_status_layout(
            title="Launcher Timed Out",
            body="This rotation edit prompt timed out. Run `/rotation edit` again to continue.",
        )
        await self._safe_edit_view()
