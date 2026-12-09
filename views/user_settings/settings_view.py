import logging

import discord

from services.user_settings.actions import load_user_settings
from services.user_settings.types import UpdateTimezoneResult, UserSettingsSnapshot
from utils.constants import GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    ViewContext,
    ViewContextMixin,
    authorize_caller_interaction,
    edit_view_from_interaction,
    safe_edit_layout_view,
    sanitize_db_error_message,
)
from views.user_settings.formatting import (
    USER_SETTINGS_VIEW_TIMEOUT_SECONDS,
    format_timezone_setting_display,
    format_timezone_updated_message,
)
from views.user_settings.modals import SetTimezoneModal

logger = logging.getLogger(__name__)


def _timezone_button_label(*, has_timezone: bool) -> str:
    return "Edit Timezone" if has_timezone else "Set Timezone"


class _SetTimezoneButton(discord.ui.Button["UserSettingsView"]):
    def __init__(self, *, has_timezone: bool) -> None:
        super().__init__(
            label=_timezone_button_label(has_timezone=has_timezone),
            style=discord.ButtonStyle.primary,
        )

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

        try:
            fresh = await load_user_settings(user=interaction.user, use_cache=False)
        except Exception as err:
            logger.exception("Failed to load user settings for user %s", interaction.user.id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        previous_timezone = view.snapshot.settings.timezone
        previous_display = format_timezone_setting_display(timezone_info=view.snapshot.timezone_info)
        fresh_display = format_timezone_setting_display(timezone_info=fresh.timezone_info)
        changed = fresh.settings.timezone != previous_timezone or fresh_display != previous_display
        view.sync_snapshot(snapshot=fresh, render=changed)
        modal = SetTimezoneModal(
            current_timezone=fresh.settings.timezone,
            author_id=view.author_id,
            on_success=view.handle_timezone_submitted,
        )
        await interaction.response.send_modal(modal)
        if changed:
            await safe_edit_layout_view(
                view=view,
                is_ephemeral=view.is_ephemeral,
                message=view.message,
                interaction=view.interaction,
                context_label="user settings",
            )


class UserSettingsView(ViewContextMixin, discord.ui.LayoutView):
    """Caller-owned settings panel displaying current personal settings and edit buttons."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        snapshot: UserSettingsSnapshot,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        timeout: float = USER_SETTINGS_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.snapshot = snapshot
        self.is_ephemeral = is_ephemeral
        self.interaction: discord.Interaction | None = interaction
        self.message: discord.Message | None = None

        self.timezone_button = _SetTimezoneButton(has_timezone=snapshot.timezone_info is not None)
        self.container: discord.ui.Container
        self.render_settings_layout()

    def render_settings_layout(
        self,
        *,
        title: str = "Your Settings",
        note: str | None = None,
        include_hint: bool = True,
    ) -> None:
        """Builds the Components V2 settings container and mounts it on this LayoutView."""
        heading = f"## {title}"
        hint = "Manage your personal preferences below. These settings apply across all servers."
        if note and include_hint:
            header_text = f"{heading}\n{note}\n\n{hint}"
        elif note:
            header_text = f"{heading}\n{note}"
        elif include_hint:
            header_text = f"{heading}\n{hint}"
        else:
            header_text = heading

        timezone_display = format_timezone_setting_display(timezone_info=self.snapshot.timezone_info)
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(header_text),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.Section(
                discord.ui.TextDisplay(f"**Timezone**\n{timezone_display}"),
                accessory=self.timezone_button,
            ),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def sync_snapshot(self, *, snapshot: UserSettingsSnapshot, render: bool = False) -> None:
        """Updates the view's snapshot and button label, optionally re-rendering the layout."""
        self.snapshot = snapshot
        self.timezone_button.label = _timezone_button_label(has_timezone=snapshot.timezone_info is not None)
        if render:
            self.render_settings_layout()

    async def handle_timezone_submitted(
        self,
        interaction: discord.Interaction,
        result: UpdateTimezoneResult,
    ) -> None:
        """Refreshes the settings panel in-place after `SetTimezoneModal` saves a change."""
        self.sync_snapshot(
            snapshot=UserSettingsSnapshot(
                settings=result.settings,
                timezone_info=result.timezone_info,
            )
        )
        self.render_settings_layout(note=format_timezone_updated_message(result=result))
        await edit_view_from_interaction(interaction=interaction, view=self)

    def disable_all(self) -> None:
        self.timezone_button.disabled = True

    async def on_timeout(self) -> None:
        self.disable_all()
        self.render_settings_layout(
            title="Your Settings (Timed Out)",
            note="This settings panel timed out. Run `/settings view` or `@grouchibot settings` again to make changes.",
            include_hint=False,
        )
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="user settings",
        )
