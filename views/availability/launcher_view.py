from collections.abc import Awaitable, Callable
from typing import Final

import discord

from services.availability.types import SaveAvailabilityResult, UserAvailabilityState
from views.availability.formatting import AVAILABILITY_VIEW_TIMEOUT_SECONDS
from views.availability.modals import AvailabilityModalKind, build_availability_modal
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    ViewContext,
    ViewContextMixin,
    authorize_caller_interaction,
    edit_view_from_interaction,
    safe_edit_layout_view,
)

# Maps each modal kind to `(button_label, heading, instruction)` so weekly and special launchers share one path.
_LAUNCHER_COPY: Final[dict[AvailabilityModalKind, tuple[str, str, str]]] = {
    "weekly": (
        "Edit Weekly",
        "Edit Weekly Availability",
        "Click **Edit Weekly** below to open the form for your recurring weekly schedule.",
    ),
    "special": (
        "Edit Special Hours",
        "Edit Special Hours",
        "Click **Edit Special Hours** below to open the form for your active special hours and days off.",
    ),
}


class _OpenAvailabilityModalButton(discord.ui.Button["AvailabilityEditLauncherView"]):
    def __init__(self, *, label: str) -> None:
        super().__init__(label=label, style=discord.ButtonStyle.primary)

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

        modal = build_availability_modal(
            kind=view.kind,
            state=view.state,
            author_id=view.author_id,
            embed_color=view.embed_color,
            on_success=view.handle_schedule_saved,
        )
        await interaction.response.send_modal(modal)


class _CancelAvailabilityLauncherButton(discord.ui.Button["AvailabilityEditLauncherView"]):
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
            body="No changes were made to your saved availability.",
        )
        await edit_view_from_interaction(interaction=interaction, view=view)


class AvailabilityEditLauncherView(ViewContextMixin, discord.ui.LayoutView):
    """Caller-only launcher card that opens a pre-filled availability modal without extra DB reads."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        kind: AvailabilityModalKind,
        state: UserAvailabilityState,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        on_saved: Callable[[discord.Interaction, SaveAvailabilityResult], Awaitable[None]] | None = None,
        timeout: float = AVAILABILITY_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        if kind not in _LAUNCHER_COPY:
            raise ValueError(f"Unsupported availability launcher kind: {kind!r}")

        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.kind: AvailabilityModalKind = kind
        self.state = state
        self.is_ephemeral = is_ephemeral
        self.interaction = interaction
        self.on_saved = on_saved
        self.message: discord.Message | None = None

        button_label, _, _ = _LAUNCHER_COPY[kind]
        self.open_button = _OpenAvailabilityModalButton(label=button_label)
        self.cancel_button = _CancelAvailabilityLauncherButton()
        self.container: discord.ui.Container
        self.render_prompt_layout()

    def _build_prompt_text(self) -> str:
        _, heading, instruction = _LAUNCHER_COPY[self.kind]
        lines = [f"## {heading}", instruction]
        tz_info = self.state.timezone_info
        if tz_info is not None:
            lines.append(f"-# Times in `{tz_info.iana}` (`{tz_info.utc_offset}`)")
        return "\n".join(lines)

    def render_prompt_layout(self) -> None:
        """Renders the initial prompt with the open-modal and cancel buttons."""
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(self._build_prompt_text()),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(self.open_button, self.cancel_button),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def render_status_layout(self, *, title: str, body: str) -> None:
        """Replaces the prompt body with a terminal status message and current button states."""
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(f"## {title}\n{body}"),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(self.open_button, self.cancel_button),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    async def handle_schedule_saved(
        self,
        interaction: discord.Interaction,
        result: SaveAvailabilityResult,
    ) -> None:
        """Closes the launcher after confirmation, updates its status, and notifies any parent view."""
        self.disable_all()
        self.stop()
        title = "Availability Updated" if result.changed else "No Changes Made"
        body = (
            "Your availability has been updated."
            if result.changed
            else "No changes were made to your saved availability."
        )
        self.render_status_layout(title=title, body=body)
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="availability edit launcher",
        )
        if self.on_saved is not None:
            await self.on_saved(interaction, result)

    def disable_all(self) -> None:
        """Disables both launcher buttons."""
        self.open_button.disabled = True
        self.cancel_button.disabled = True

    async def on_timeout(self) -> None:
        """Disables controls and marks the launcher as timed out."""
        self.disable_all()
        self.render_status_layout(
            title="Edit Timed Out",
            body="Edit prompt timed out. No changes were made to your saved availability.",
        )
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="availability edit launcher",
        )
