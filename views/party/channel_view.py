import logging
from typing import Final

import discord

from data.party.models import Party
from services.party.errors import PartyError, PartyErrorCode
from services.party.mutations import update_party_channel
from services.party.types import ALLOWED_PARTY_CHANNEL_TYPES, PartyId, PartyRef
from utils.constants import GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    ViewContext,
    ViewContextMixin,
    authorize_caller_interaction,
    defer_and_authorize_caller_interaction,
    edit_view_from_interaction,
    safe_edit_layout_view,
    sanitize_db_error_message,
)
from views.party.formatting import (
    PARTY_NO_LONGER_EXISTS_ERROR,
    PARTY_VIEW_TIMEOUT_SECONDS,
    format_party_channel_display,
    format_party_channel_updated_note,
    format_party_error_message,
    format_party_role_warnings,
    format_party_title,
)

logger = logging.getLogger(__name__)

_CHANNEL_EDITOR_HINT: Final[str] = "Use the selector below to attach a text channel or thread to this party."
_CHANNEL_EDITOR_TIMEOUT_NOTE: Final[str] = "This channel editor timed out. Run `/party channel` again to continue."


def _build_default_channel_values(*, channel_id: int | None) -> list[discord.SelectDefaultValue]:
    """Builds the default selection list for `PartyChannelSelect` from a persisted channel ID."""
    if channel_id is None:
        return []
    # Pass the ID directly without checking the guild cache so uncached private or archived threads stay selected.
    return [discord.SelectDefaultValue(id=channel_id, type=discord.SelectDefaultValueType.channel)]


class PartyChannelSelect(discord.ui.ChannelSelect["PartyChannelEditView"]):
    """Single-channel selector restricted to text channels, public threads, and private threads."""

    def __init__(self, *, channel_id: int | None) -> None:
        super().__init__(
            channel_types=list(ALLOWED_PARTY_CHANNEL_TYPES),
            placeholder="Select a text channel or thread (clear to detach)...",
            min_values=0,
            max_values=1,
            default_values=_build_default_channel_values(channel_id=channel_id),
        )

    def sync_selected(self, *, channel_id: int | None) -> None:
        """Updates the select default value to match the party's persisted channel ID."""
        self.default_values = _build_default_channel_values(channel_id=channel_id)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        if not await defer_and_authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        selected_channel = self.values[0] if self.values else None
        await view.apply_channel_selection(interaction=interaction, channel=selected_channel)


class ClearPartyChannelButton(discord.ui.Button["PartyChannelEditView"]):
    """One-click button that clears the party's currently attached channel."""

    def __init__(self, *, disabled: bool) -> None:
        super().__init__(
            label="Clear Channel",
            style=discord.ButtonStyle.secondary,
            disabled=disabled,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        if not await defer_and_authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        await view.apply_channel_selection(interaction=interaction, channel=None)


class DonePartyChannelButton(discord.ui.Button["PartyChannelEditView"]):
    """Button that closes the channel editor and disables its controls."""

    def __init__(self) -> None:
        super().__init__(label="Done", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        view.disable_all()
        view.stop()
        view.render_layout(
            title_suffix="(Closed)",
            note="Finished editing party channel.",
            include_hint=False,
        )
        await edit_view_from_interaction(interaction=interaction, view=view)


class PartyChannelEditView(ViewContextMixin, discord.ui.LayoutView):
    """Ephemeral caller-only Components V2 editor for attaching or clearing a party's channel."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        party: Party,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        timeout: float = PARTY_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        if party.id is None:
            raise ValueError("party.id is required for PartyChannelEditView")
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.party = party
        self.party_id: PartyId = party.id
        self.is_ephemeral = is_ephemeral
        self.interaction: discord.Interaction | None = interaction
        self.message: discord.Message | None = None
        self._deleted = False

        self.channel_select = PartyChannelSelect(channel_id=party.channel_id)
        self.clear_button = ClearPartyChannelButton(disabled=(party.channel_id is None))
        self.done_button = DonePartyChannelButton()

        self.container: discord.ui.Container
        self.render_layout()

    def _capture_message(self, *, interaction: discord.Interaction) -> None:
        if not self.is_ephemeral and self.message is None and interaction.message is not None:
            self.message = interaction.message

    def render_layout(
        self,
        *,
        title_suffix: str | None = None,
        note: str | None = None,
        include_hint: bool = True,
    ) -> None:
        """Builds the Components V2 channel editor container and mounts it on this LayoutView."""
        base_title = format_party_title(alias=self.party.alias, name=self.party.name)
        heading = f"{base_title} {title_suffix}" if title_suffix else base_title

        if note and include_hint:
            header_text = f"{heading}\n{note}\n\n{_CHANNEL_EDITOR_HINT}"
        elif note:
            header_text = f"{heading}\n{note}"
        elif include_hint:
            header_text = f"{heading}\n{_CHANNEL_EDITOR_HINT}"
        else:
            header_text = heading

        channel_display = format_party_channel_display(channel_id=self.party.channel_id)
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(header_text),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay(f"**Attached Channel**\n{channel_display}"),
            discord.ui.ActionRow(self.channel_select),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(self.clear_button, self.done_button),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def render_deleted_layout(self) -> None:
        """Renders the terminal unavailable state when the party was deleted externally."""
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(f"## Party Unavailable\n{PARTY_NO_LONGER_EXISTS_ERROR}"),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(self.clear_button, self.done_button),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def sync_from_party(
        self,
        *,
        party: Party,
        note: str | None = None,
        rebuild: bool = True,
    ) -> None:
        """Synchronizes view controls and rendered text with a persisted `Party` snapshot."""
        self.party = party
        self.channel_select.sync_selected(channel_id=party.channel_id)
        self.clear_button.disabled = party.channel_id is None
        if rebuild:
            self.render_layout(note=note)

    async def apply_channel_selection(
        self,
        *,
        interaction: discord.Interaction,
        channel: object | None,
    ) -> None:
        """Persists a selected or cleared channel and updates the editor view."""
        ctx = self.sync_guild_context(interaction=interaction)
        try:
            result = await update_party_channel(
                ctx=ctx,
                actor=interaction.user,
                party=PartyRef.by_id(self.party_id),
                channel=channel,
            )
        except PartyError as err:
            await self._handle_update_error(interaction=interaction, error=err)
            return
        except Exception as err:
            logger.exception("Failed to update channel for party %s in server %s", self.party_id, ctx.guild_id)
            self.channel_select.sync_selected(channel_id=self.party.channel_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        self.sync_from_party(
            party=result.party,
            note=format_party_channel_updated_note(result=result),
        )
        await edit_view_from_interaction(interaction=interaction, view=self)
        warning_text = format_party_role_warnings(warnings=result.role_warnings)
        if warning_text is not None:
            await send_ephemeral_notice(interaction=interaction, message=warning_text)

    async def _handle_update_error(
        self,
        *,
        interaction: discord.Interaction,
        error: PartyError,
    ) -> None:
        formatted_message = format_party_error_message(error=error)
        if error.code in {PartyErrorCode.CHANNEL_ALREADY_ATTACHED, PartyErrorCode.CHANNEL_INVALID_TYPE}:
            # Reset Discord's select component back to the saved channel so invalid/conflicting picks do not stick.
            self.sync_from_party(party=self.party, note=None)
            await edit_view_from_interaction(interaction=interaction, view=self)
            await send_ephemeral_notice(interaction=interaction, message=formatted_message)
            return

        if error.code is PartyErrorCode.PARTY_NOT_FOUND:
            self._deleted = True
            self.disable_all()
            self.stop()
            self.render_deleted_layout()
            await edit_view_from_interaction(interaction=interaction, view=self)
            await send_ephemeral_notice(interaction=interaction, message=PARTY_NO_LONGER_EXISTS_ERROR)
            return

        if error.code is PartyErrorCode.PERMISSION_DENIED:
            self.channel_select.sync_selected(channel_id=self.party.channel_id)
            self.disable_all()
            self.stop()
            self.render_layout(
                title_suffix="(Closed)",
                note=formatted_message,
                include_hint=False,
            )
            await edit_view_from_interaction(interaction=interaction, view=self)
            await send_ephemeral_notice(interaction=interaction, message=formatted_message)
            return

        self.sync_from_party(party=self.party, note=None)
        await edit_view_from_interaction(interaction=interaction, view=self)
        await send_ephemeral_notice(interaction=interaction, message=formatted_message)

    def disable_all(self) -> None:
        """Disables every interactive control on the channel editor."""
        self.channel_select.disabled = True
        self.clear_button.disabled = True
        self.done_button.disabled = True

    async def on_timeout(self) -> None:
        self.disable_all()
        if not self._deleted:
            self.render_layout(
                title_suffix="(Timed Out)",
                note=_CHANNEL_EDITOR_TIMEOUT_NOTE,
                include_hint=False,
            )
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="party channel editor",
        )
