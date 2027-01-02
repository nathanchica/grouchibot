import logging
from collections.abc import Sequence
from dataclasses import replace

import discord

from data.guild_roster_watch.models import ServerGuildRosterWatchConfig
from domain.guild_roster_watch.constants import GUILD_ROSTER_WATCH_MAX_GUILDS
from services.server_config.guild_roster_watch import (
    RegisterWatchedGuildResult,
    get_guild_roster_watch_missing_channel_permissions,
    is_guild_roster_watch_channel_cached,
)
from utils.discord_text import escape_discord_text
from views.components import safe_edit_layout_view
from views.context import ViewContext, ViewContextMixin
from views.server_config.formatting import SERVER_CONFIG_EDIT_TIMEOUT_SECONDS
from views.server_config.guild_roster_watch_controls import (
    DoneGuildRosterWatchEditingButton,
    GuildRosterWatchChannelSelect,
    RegisterWatchedGuildButton,
    RemoveWatchedGuildButton,
    ResetGuildRosterWatchButton,
)
from views.server_config.guild_roster_watch_formatting import (
    format_guild_roster_watch_channel_display,
    format_guild_roster_watch_status_display,
    format_guild_roster_watch_status_warning,
)

logger = logging.getLogger(__name__)


class GuildRosterWatchConfigEditView(ViewContextMixin, discord.ui.LayoutView):
    """Components V2 vertical configuration editor for per-server guild roster watch settings."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        config: ServerGuildRosterWatchConfig | None,
        missing_permissions: Sequence[str] | None = None,
        timeout: float = SERVER_CONFIG_EDIT_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.config = config
        self.message: discord.Message | None = None
        self._controls_disabled: bool = False
        self.remove_buttons: list[RemoveWatchedGuildButton] = []

        if missing_permissions is None:
            self.missing_permissions = get_guild_roster_watch_missing_channel_permissions(
                guild=view_ctx.guild,
                channel_id=config.channel_id if config is not None else None,
            )
        else:
            self.missing_permissions = tuple(missing_permissions)

        channel_id = config.channel_id if config is not None else None
        self.channel_select = GuildRosterWatchChannelSelect(channel_id=channel_id)
        self.register_button = RegisterWatchedGuildButton()
        self.reset_button = ResetGuildRosterWatchButton()
        self.done_button = DoneGuildRosterWatchEditingButton()

        self.container: discord.ui.Container
        self.render_editor_layout()

    def render_editor_layout(
        self,
        *,
        title: str = "Guild Roster Watch Configuration",
        note: str | None = None,
        include_hint: bool = True,
    ) -> None:
        """Builds the vertical Components V2 container while staying within Discord's 40-component limit."""
        # Phase 1: Group header, status, and channel label into one TextDisplay to budget for 10 guild rows.
        heading = f"## {title}"
        hint = (
            "Select an announcement channel and register up to 10 Windia guilds "
            "to enable daily 00:00 UTC departure checks."
        )
        warning_note = (
            format_guild_roster_watch_status_warning(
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

        channel_id = self.config.channel_id if self.config is not None else None
        status_display = format_guild_roster_watch_status_display(config=self.config)
        channel_display = format_guild_roster_watch_channel_display(channel_id=channel_id)
        header_parts.append(f"**Status**\n{status_display}")
        header_parts.append(f"**Announcement Channel**\n{channel_display}")
        top_text = "\n\n".join(header_parts)

        # Phase 2: Render up to 10 guild Section rows (each uses 3 components: Section + TextDisplay + Button).
        all_guilds = self.config.guilds if self.config is not None else ()
        visible_guilds = all_guilds[:GUILD_ROSTER_WATCH_MAX_GUILDS]
        guilds_heading = f"**Registered Guilds ({len(all_guilds)}/{GUILD_ROSTER_WATCH_MAX_GUILDS})**"
        if not visible_guilds:
            guilds_heading = f"{guilds_heading}\nNone"

        self.remove_buttons = []
        guild_sections: list[discord.ui.Section] = []
        for index, guild_row in enumerate(visible_guilds, start=1):
            remove_button = RemoveWatchedGuildButton(
                guild_name=guild_row.guild_name,
                disabled=self._controls_disabled,
            )
            self.remove_buttons.append(remove_button)
            safe_name = escape_discord_text(text=guild_row.guild_name)
            guild_sections.append(
                discord.ui.Section(
                    discord.ui.TextDisplay(f"{index}. {safe_name}"),
                    accessory=remove_button,
                )
            )

        # Keep Register Guild disabled when closed/timed out or once the server reaches the 10-guild cap.
        self.register_button.disabled = self._controls_disabled or len(all_guilds) >= GUILD_ROSTER_WATCH_MAX_GUILDS

        # Total components at 10/10 guilds:
        # Container(1) + TextDisplay(1) + ActionRow(2) + TextDisplay(1)
        # + 10*Section(30) + Separator(1) + ActionRow(4) = 40
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(top_text),
            discord.ui.ActionRow(self.channel_select),
            discord.ui.TextDisplay(guilds_heading),
            *guild_sections,
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(self.register_button, self.reset_button, self.done_button),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def sync_from_config(
        self,
        *,
        config: ServerGuildRosterWatchConfig | None,
        guild: discord.Guild | None,
        missing_permissions: Sequence[str] | None = None,
        note: str | None = None,
        rebuild: bool = True,
    ) -> None:
        """Synchronizes editor state and channel defaults from `config` and re-renders the layout."""
        previous_channel_id = self.config.channel_id if self.config is not None else None
        self.config = config
        self.view_ctx = replace(self.view_ctx, guild=guild)
        channel_id = config.channel_id if config is not None else None

        if missing_permissions is not None:
            self.missing_permissions = tuple(missing_permissions)
        elif channel_id is None:
            self.missing_permissions = ()
        elif channel_id == previous_channel_id and not is_guild_roster_watch_channel_cached(
            guild=guild,
            channel_id=channel_id,
        ):
            # Preserve prior REST-resolved permission warnings when an uncached thread is unchanged.
            pass
        else:
            self.missing_permissions = get_guild_roster_watch_missing_channel_permissions(
                guild=guild,
                channel_id=channel_id,
            )

        self.channel_select.sync_selected(channel_id=channel_id)
        if rebuild:
            self.render_editor_layout(note=note)

    async def handle_guild_registered(self, result: RegisterWatchedGuildResult) -> None:
        """Refreshes the main editor panel after an ephemeral guild registration succeeds."""
        if self.is_finished():
            return
        safe_name = escape_discord_text(text=result.registered_guild.guild_name)
        self.sync_from_config(
            config=result.config,
            guild=self.guild,
            note=f"Registered **{safe_name}** (baseline roster captured).",
        )
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=False,
            message=self.message,
            interaction=None,
            context_label="guild roster watch config editor",
        )

    async def handle_reset_confirmed(self) -> None:
        """Refreshes the main editor panel after an ephemeral Reset confirmation succeeds."""
        if self.is_finished():
            return
        self.sync_from_config(
            config=None,
            guild=self.guild,
            missing_permissions=(),
            note="Guild roster watch settings reset. Daily departure checks are now disabled.",
        )
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=False,
            message=self.message,
            interaction=None,
            context_label="guild roster watch config editor",
        )

    def disable_all(self) -> None:
        """Marks the editor disabled and disables every control, including per-row Remove buttons."""
        self._controls_disabled = True
        for item in (
            self.channel_select,
            self.register_button,
            self.reset_button,
            self.done_button,
            *self.remove_buttons,
        ):
            item.disabled = True

    async def on_timeout(self) -> None:
        self.disable_all()
        if self.message is None:
            return
        self.render_editor_layout(
            title="Guild Roster Watch Configuration (Timed Out)",
            note="This configuration editor timed out. Run `config guildrosterwatch edit` again to open a new one.",
            include_hint=False,
        )
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=False,
            message=self.message,
            interaction=None,
            context_label="guild roster watch config editor",
        )
