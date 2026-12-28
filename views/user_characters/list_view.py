from collections.abc import Sequence
from typing import Final

import discord

from services.user_characters.types import ServerCharactersSnapshot
from utils.perms import has_role
from utils.validation import is_strict_int
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    ViewContext,
    build_default_role_values,
    defer_and_authorize_caller_interaction,
    edit_view_from_interaction,
    require_positive_int,
)
from views.roster import MAX_ROSTER_SELECT_OPTIONS, CharacterRosterEntry, CharacterRosterView
from views.user_characters.character_view import CharacterRosterSelect
from views.user_characters.formatting import (
    SERVER_CHARACTERS_EMPTY_MESSAGE,
    SERVER_CHARACTERS_PAGE_SIZE,
    build_server_characters_roster_entries,
    format_server_characters_empty_text,
    format_server_characters_filtered_header,
    format_server_characters_list_header,
)

SERVER_CHARACTERS_ROLE_SELECT_PLACEHOLDER: Final[str] = "Filter by role (clear for all)..."


def _normalize_selected_role_id(*, role: discord.Role | None, guild_id: int | None) -> int | None:
    """Returns a valid non-default role ID for `guild_id`, or `None` to mean unfiltered."""
    if role is None:
        return None
    role_id = getattr(role, "id", None)
    if not is_strict_int(role_id) or role_id <= 0:
        return None

    # Ignore roles belonging to a different guild when guild metadata is present.
    role_guild_id = getattr(getattr(role, "guild", None), "id", None)
    if is_strict_int(role_guild_id) and guild_id is not None and role_guild_id != guild_id:
        return None

    # Treat @everyone as unfiltered (matches `/characters noreg`).
    is_default_fn = getattr(role, "is_default", None)
    if (callable(is_default_fn) and is_default_fn() is True) or (guild_id is not None and role_id == guild_id):
        return None
    return role_id


def _filter_entries_by_role(
    *,
    entries: Sequence[CharacterRosterEntry],
    role_id: int,
    guild: discord.Guild | None,
) -> tuple[CharacterRosterEntry, ...]:
    """Filters roster entries to cached guild members who currently hold `role_id`."""
    if guild is None:
        return ()
    get_member = getattr(guild, "get_member", None)
    if not callable(get_member):
        return ()

    # Cache role checks per user since one member can own up to 10 registered characters.
    matches_by_user_id: dict[int, bool] = {}
    filtered: list[CharacterRosterEntry] = []
    for entry in entries:
        matches = matches_by_user_id.get(entry.user_id)
        if matches is None:
            member = get_member(entry.user_id)
            matches = member is not None and has_role(user=member, role_id=role_id)
            matches_by_user_id[entry.user_id] = matches
        if matches:
            filtered.append(entry)
    return tuple(filtered)


class ServerCharactersRoleSelect(discord.ui.RoleSelect["ServerCharactersListView"]):
    """Caller-only single-role picker that filters the server characters list in memory."""

    def __init__(self) -> None:
        super().__init__(
            placeholder=SERVER_CHARACTERS_ROLE_SELECT_PLACEHOLDER,
            min_values=0,
            max_values=1,
            default_values=[],
        )

    def sync_selected(self, *, role_id: int | None, guild: discord.Guild | None) -> None:
        """Updates the picker's displayed default role, dropping roles deleted from `guild`."""
        if role_id is None:
            self.default_values = []
            return
        # Guard against minimal mock guilds that do not expose get_role().
        resolved_guild = guild if callable(getattr(guild, "get_role", None)) else None
        self.default_values = build_default_role_values(
            role_ids=(role_id,),
            guild=resolved_guild,
            limit=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return

        # Snapshot the selected role before yielding to async authorization.
        selected_role = self.values[0] if self.values else None
        view._capture_message(interaction=interaction)

        # Only the user who invoked the command can change the role filter on this roster card.
        if not await defer_and_authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        # Serialize filter mutations and edits with on_timeout so a timeout always wins as the final message state.
        async with view._page_lock:
            if view._disabled or view.is_finished():
                return

            view.view_ctx = view.view_ctx.with_interaction(interaction=interaction)
            view.set_role_filter(role=selected_role)
            # Always edit the message even when @everyone normalizes to unfiltered so Discord clears the picker UI.
            await edit_view_from_interaction(interaction=interaction, view=view)


class ServerCharactersListView(CharacterRosterView):
    """Paginated server character roster with role filter and character profile dropdowns."""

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

        # Initialize filter state before super().__init__ runs layout/control hooks.
        self._base_header_text = header_text
        self._base_empty_text = empty_text
        self._all_entries: tuple[CharacterRosterEntry, ...] = tuple(entries)
        self.selected_role_id: int | None = None
        self._role_sync_guild: discord.Guild | None = None
        self.role_select: ServerCharactersRoleSelect
        self.character_select: CharacterRosterSelect
        super().__init__(
            view_ctx=view_ctx,
            header_text=header_text,
            entries=self._all_entries,
            empty_text=empty_text,
            singular="character",
            plural="characters",
            page_size=page_size,
            is_ephemeral=is_ephemeral,
            interaction=interaction,
            context_label="server characters list",
        )

    def _has_role_filter_control(self) -> bool:
        """Shows the role filter dropdown whenever the server has at least one registered character."""
        return bool(self._all_entries)

    def _init_extra_controls(self) -> None:
        self.role_select = ServerCharactersRoleSelect()
        self.character_select = CharacterRosterSelect(
            on_capture_message=lambda interaction: self._capture_message(interaction=interaction),
            on_reset_selection=self.reset_selection,
        )

    def _sync_controls(self) -> None:
        super()._sync_controls()
        self.role_select.disabled = self._disabled
        sync_guild = self._role_sync_guild if self._role_sync_guild is not None else self.guild
        self.role_select.sync_selected(role_id=self.selected_role_id, guild=sync_guild)

        start, page_entries = self._active_page_slice()
        self.character_select.disabled = self._disabled
        self.character_select.sync_entries(
            entries=page_entries,
            start_index=start + 1,
        )

    def _has_interactive_controls(self) -> bool:
        return (
            self._has_role_filter_control() or self.character_select.has_options or super()._has_interactive_controls()
        )

    def _build_action_rows(self) -> list[discord.ui.ActionRow]:
        rows: list[discord.ui.ActionRow] = []
        # Row order: role filter above the character profile lookup dropdown, pagination buttons at the bottom.
        if self._has_role_filter_control():
            rows.append(discord.ui.ActionRow(self.role_select))
        if self.character_select.has_options:
            rows.append(discord.ui.ActionRow(self.character_select))
        rows.extend(super()._build_action_rows())
        return rows

    def set_role_filter(self, *, role: discord.Role | None, guild: discord.Guild | None = None) -> None:
        """Filters the active roster by `role` (clearing or `@everyone` restores all entries) and resets to page 1."""
        resolved_guild = guild if guild is not None else self.guild
        raw_guild_id = getattr(resolved_guild, "id", None)
        guild_id = raw_guild_id if is_strict_int(raw_guild_id) else None

        role_id = _normalize_selected_role_id(role=role, guild_id=guild_id)
        self.selected_role_id = role_id

        if role_id is None:
            filtered_entries = self._all_entries
            header_text = self._base_header_text
            empty_text = self._base_empty_text
        else:
            filtered_entries = _filter_entries_by_role(
                entries=self._all_entries,
                role_id=role_id,
                guild=resolved_guild,
            )
            header_text = format_server_characters_filtered_header(
                base_header=self._base_header_text,
                role_id=role_id,
            )
            empty_text = format_server_characters_empty_text(role_id=role_id)

        # Temporarily bind resolved_guild so _sync_controls validates default_values against the same guild.
        self._role_sync_guild = resolved_guild
        try:
            self.set_entries(
                entries=filtered_entries,
                header_text=header_text,
                empty_text=empty_text,
                page=0,
            )
        finally:
            self._role_sync_guild = None

    async def reset_selection(self) -> None:
        """Clears the selected dropdown option on the list message without changing the active page."""
        async with self._page_lock:
            if self._disabled or self.is_finished():
                return
            # Re-sync the role picker so a deleted role does not fail the edit with a stale default ID.
            self.role_select.sync_selected(role_id=self.selected_role_id, guild=self.guild)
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
