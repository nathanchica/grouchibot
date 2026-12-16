from collections.abc import Sequence

import discord

from services.user_characters.types import ServerCharactersSnapshot
from views.common import ViewContext, require_positive_int
from views.roster import MAX_ROSTER_SELECT_OPTIONS, CharacterRosterEntry, CharacterRosterView
from views.user_characters.character_view import CharacterRosterSelect
from views.user_characters.formatting import (
    SERVER_CHARACTERS_EMPTY_MESSAGE,
    SERVER_CHARACTERS_PAGE_SIZE,
    build_server_characters_roster_entries,
    format_server_characters_list_header,
)


class ServerCharactersListView(CharacterRosterView):
    """Paginated server character roster with a per-page select dropdown to view character profiles."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        header_text: str,
        entries: Sequence[CharacterRosterEntry],
        empty_text: str = SERVER_CHARACTERS_EMPTY_MESSAGE,
        page_size: int = SERVER_CHARACTERS_PAGE_SIZE,
        is_ephemeral: bool = False,
        interaction: discord.Interaction | None = None,
    ) -> None:
        require_positive_int(value=page_size, name="page_size")
        if page_size > MAX_ROSTER_SELECT_OPTIONS:
            raise ValueError(f"page_size cannot exceed {MAX_ROSTER_SELECT_OPTIONS}")

        self.character_select: CharacterRosterSelect
        super().__init__(
            view_ctx=view_ctx,
            header_text=header_text,
            entries=entries,
            empty_text=empty_text,
            singular="character",
            plural="characters",
            page_size=page_size,
            is_ephemeral=is_ephemeral,
            interaction=interaction,
            context_label="server characters list",
        )

    def _init_extra_controls(self) -> None:
        self.character_select = CharacterRosterSelect(
            on_capture_message=lambda interaction: self._capture_message(interaction=interaction),
            on_reset_selection=self.reset_selection,
        )

    def _sync_controls(self) -> None:
        super()._sync_controls()
        start, page_entries = self._active_page_slice()
        self.character_select.disabled = self._disabled
        self.character_select.sync_entries(
            entries=page_entries,
            start_index=start + 1,
        )

    def _has_interactive_controls(self) -> bool:
        return self.character_select.has_options or super()._has_interactive_controls()

    def _build_action_rows(self) -> list[discord.ui.ActionRow]:
        rows: list[discord.ui.ActionRow] = []
        if self.character_select.has_options:
            rows.append(discord.ui.ActionRow(self.character_select))
        rows.extend(super()._build_action_rows())
        return rows

    async def reset_selection(self) -> None:
        """Clears the selected dropdown option on the list message without changing the active page."""
        if self._disabled:
            return
        await self._safe_edit_view()


def build_server_characters_list_view(
    *,
    view_ctx: ViewContext,
    snapshot: ServerCharactersSnapshot,
    page_size: int = SERVER_CHARACTERS_PAGE_SIZE,
) -> ServerCharactersListView:
    """Builds a paginated `ServerCharactersListView` listing all registered characters in a server."""
    return ServerCharactersListView(
        view_ctx=view_ctx,
        header_text=format_server_characters_list_header(guild=view_ctx.guild),
        entries=build_server_characters_roster_entries(snapshot=snapshot),
        empty_text=SERVER_CHARACTERS_EMPTY_MESSAGE,
        page_size=page_size,
    )
