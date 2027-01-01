import logging
from collections.abc import Sequence
from dataclasses import replace

import discord

from data.daily_levelup.models import ServerDailyLevelupConfig
from services.server_config.daily_levelup import (
    get_daily_levelup_missing_channel_permissions,
    is_daily_levelup_channel_cached,
    resolve_daily_levelup_show_streaks,
)
from views.components import safe_edit_layout_view
from views.context import ViewContext, ViewContextMixin
from views.server_config.daily_levelup_controls import (
    DailyLevelupChannelSelect,
    DailyLevelupRolesSelect,
    DoneDailyLevelupEditingButton,
    EditDailyLevelupMessageButton,
    PreviewDailyLevelupButton,
    ResetDailyLevelupButton,
    ToggleDailyLevelupStreaksButton,
)
from views.server_config.daily_levelup_formatting import (
    format_daily_levelup_channel_display,
    format_daily_levelup_message_display,
    format_daily_levelup_roles_display,
    format_daily_levelup_status_display,
    format_daily_levelup_status_warning,
    format_daily_levelup_streaks_display,
)
from views.server_config.formatting import SERVER_CONFIG_EDIT_TIMEOUT_SECONDS

logger = logging.getLogger(__name__)


class DailyLevelupConfigEditView(ViewContextMixin, discord.ui.LayoutView):
    """Components V2 vertical configuration editor for per-server daily level-up announcements."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        config: ServerDailyLevelupConfig | None,
        missing_permissions: Sequence[str] | None = None,
        timeout: float = SERVER_CONFIG_EDIT_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.config = config
        self.message: discord.Message | None = None
        if missing_permissions is None:
            self.missing_permissions = get_daily_levelup_missing_channel_permissions(
                guild=view_ctx.guild,
                channel_id=config.channel_id if config is not None else None,
            )
        else:
            self.missing_permissions = tuple(missing_permissions)

        channel_id = config.channel_id if config is not None else None
        role_ids = config.allowed_role_ids if config is not None else ()
        show_streaks = resolve_daily_levelup_show_streaks(config=config)

        self.channel_select = DailyLevelupChannelSelect(channel_id=channel_id)
        self.roles_select = DailyLevelupRolesSelect(role_ids=role_ids, guild=view_ctx.guild)
        self.edit_message_button = EditDailyLevelupMessageButton()
        self.toggle_streaks_button = ToggleDailyLevelupStreaksButton(show_streaks=show_streaks)
        self.preview_button = PreviewDailyLevelupButton()
        self.reset_button = ResetDailyLevelupButton()
        self.done_button = DoneDailyLevelupEditingButton()

        self.container: discord.ui.Container
        self.render_editor_layout(guild=view_ctx.guild)

    def render_editor_layout(
        self,
        *,
        guild: discord.Guild | None,
        title: str = "Daily Level-Up Configuration",
        note: str | None = None,
        include_hint: bool = True,
    ) -> None:
        """Builds the vertical Components V2 editor container and mounts it on this LayoutView."""
        heading = f"## {title}"
        hint = "Select an announcement channel and at least one allowed role to enable daily 00:00 UTC level-up posts."
        warning_note = (
            format_daily_levelup_status_warning(
                config=self.config,
                missing_permissions=self.missing_permissions,
            )
            if include_hint
            else None
        )
        header_parts = [heading]
        if note:
            header_parts.append(note)
        if warning_note:
            header_parts.append(warning_note)
        if include_hint:
            header_parts.append(hint)
        header_text = "\n\n".join(header_parts)

        channel_id = self.config.channel_id if self.config is not None else None
        role_ids = self.config.allowed_role_ids if self.config is not None else ()
        message = self.config.message if self.config is not None else None
        show_streaks = resolve_daily_levelup_show_streaks(config=self.config)

        status_display = format_daily_levelup_status_display(config=self.config)
        channel_display = format_daily_levelup_channel_display(channel_id=channel_id)
        roles_display = format_daily_levelup_roles_display(role_ids=role_ids, guild=guild)
        message_display = format_daily_levelup_message_display(message=message)
        streaks_display = format_daily_levelup_streaks_display(show_streaks=show_streaks)

        self.container = discord.ui.Container(
            discord.ui.TextDisplay(header_text),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay(f"**Status**\n{status_display}"),
            discord.ui.Separator(visible=False, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay(f"**Announcement Channel**\n{channel_display}"),
            discord.ui.ActionRow(self.channel_select),
            discord.ui.Separator(visible=False, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay(f"**Allowed Roles**\n{roles_display}"),
            discord.ui.ActionRow(self.roles_select),
            discord.ui.Separator(visible=False, spacing=discord.SeparatorSpacing.small),
            discord.ui.Section(
                discord.ui.TextDisplay(f"**Message**\n{message_display}"),
                accessory=self.edit_message_button,
            ),
            discord.ui.Separator(visible=False, spacing=discord.SeparatorSpacing.small),
            discord.ui.Section(
                discord.ui.TextDisplay(f"**Level-Up Streaks**\n{streaks_display}"),
                accessory=self.toggle_streaks_button,
            ),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(self.preview_button, self.reset_button, self.done_button),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def sync_from_config(
        self,
        *,
        config: ServerDailyLevelupConfig | None,
        guild: discord.Guild | None,
        missing_permissions: Sequence[str] | None = None,
        note: str | None = None,
        rebuild: bool = True,
    ) -> None:
        """Synchronizes editor state and dropdown defaults from `config` and re-renders the layout."""
        previous_channel_id = self.config.channel_id if self.config is not None else None
        self.config = config
        self.view_ctx = replace(self.view_ctx, guild=guild)
        channel_id = config.channel_id if config is not None else None
        role_ids = config.allowed_role_ids if config is not None else ()

        if missing_permissions is not None:
            self.missing_permissions = tuple(missing_permissions)
        elif channel_id is None:
            self.missing_permissions = ()
        elif channel_id == previous_channel_id and not is_daily_levelup_channel_cached(
            guild=guild,
            channel_id=channel_id,
        ):
            # Preserve prior REST-resolved permission warnings when an uncached thread is unchanged.
            pass
        else:
            self.missing_permissions = get_daily_levelup_missing_channel_permissions(
                guild=guild,
                channel_id=channel_id,
            )

        self.channel_select.sync_selected(channel_id=channel_id)
        self.roles_select.sync_selected(role_ids=role_ids, guild=guild)
        self.toggle_streaks_button.sync_enabled(show_streaks=resolve_daily_levelup_show_streaks(config=config))
        if rebuild:
            self.render_editor_layout(guild=guild, note=note)

    async def handle_reset_confirmed(self) -> None:
        """Refreshes the main editor panel after an ephemeral Reset confirmation succeeds."""
        self.sync_from_config(
            config=None,
            guild=self.guild,
            missing_permissions=(),
            note="Daily level-up settings reset. Announcements are now disabled.",
        )
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=False,
            message=self.message,
            interaction=None,
            context_label="daily level-up config editor",
        )

    def disable_all(self) -> None:
        for item in (
            self.channel_select,
            self.roles_select,
            self.edit_message_button,
            self.toggle_streaks_button,
            self.preview_button,
            self.reset_button,
            self.done_button,
        ):
            item.disabled = True

    async def on_timeout(self) -> None:
        self.disable_all()
        if self.message is None:
            return
        self.render_editor_layout(
            guild=self.guild,
            title="Daily Level-Up Configuration (Timed Out)",
            note="This configuration editor timed out. Run `config dailylevelup edit` again to open a new one.",
            include_hint=False,
        )
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=False,
            message=self.message,
            interaction=None,
            context_label="daily level-up config editor",
        )
