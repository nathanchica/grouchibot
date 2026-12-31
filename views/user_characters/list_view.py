from collections.abc import Callable, Sequence
from typing import Final

import discord

from data.classicrank.constants import CLASSICRANK_JOB_FAMILIES
from services.user_characters.types import ServerCharactersSnapshot
from utils.perms import has_role
from utils.text import normalize_single_line
from utils.validation import is_strict_int
from views.components import build_default_role_values, edit_view_from_interaction
from views.context import ViewContext
from views.formatting import require_positive_int
from views.interaction_auth import CALLER_ONLY_USER_CONTROL_ERROR, defer_and_authorize_caller_interaction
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
SERVER_CHARACTERS_JOB_SELECT_PLACEHOLDER: Final[str] = "Filter by job (clear for all)..."

# Precompute lowercase lookup table so job-family normalization stays case-insensitive and fast.
_CANONICAL_JOB_FAMILIES: Final[dict[str, str]] = {family.casefold(): family for family in CLASSICRANK_JOB_FAMILIES}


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


def _normalize_selected_job_family(*, job_family: str | None) -> str | None:
    """Returns the canonical job family name from `CLASSICRANK_JOB_FAMILIES`, or `None` when unfiltered."""
    if not isinstance(job_family, str):
        return None
    normalized = normalize_single_line(text=job_family)
    if normalized is None:
        return None
    return _CANONICAL_JOB_FAMILIES.get(normalized.casefold())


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


def _filter_entries_by_job_family(
    *,
    entries: Sequence[CharacterRosterEntry],
    job_family: str,
) -> tuple[CharacterRosterEntry, ...]:
    """Filters roster entries to characters whose stored ClassicRank job family matches `job_family`."""
    target_family = _normalize_selected_job_family(job_family=job_family)
    if target_family is None:
        return ()
    target_key = target_family.casefold()

    filtered: list[CharacterRosterEntry] = []
    for entry in entries:
        if entry.character_job_family is None:
            continue
        normalized_family = normalize_single_line(text=entry.character_job_family)
        if normalized_family is not None and normalized_family.casefold() == target_key:
            filtered.append(entry)
    return tuple(filtered)


def _build_job_family_select_options() -> list[discord.SelectOption]:
    return [discord.SelectOption(label=family, value=family, default=False) for family in CLASSICRANK_JOB_FAMILIES]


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
        await view._handle_filter_interaction(
            interaction=interaction,
            apply_filter=lambda: view.set_role_filter(role=selected_role),
        )


class ServerCharactersJobSelect(discord.ui.Select["ServerCharactersListView"]):
    """Caller-only single-select picker that filters the server characters list by ClassicRank job family."""

    def __init__(self) -> None:
        # Explicitly set required=False so clearing the selection works cleanly in discord.py 2.7+.
        super().__init__(
            placeholder=SERVER_CHARACTERS_JOB_SELECT_PLACEHOLDER,
            min_values=0,
            max_values=1,
            required=False,
            options=_build_job_family_select_options(),
        )

    def sync_selected(self, *, job_family: str | None) -> None:
        """Marks the canonical active job family option as default (or clears all defaults when unfiltered)."""
        canonical = _normalize_selected_job_family(job_family=job_family)
        for option in self.options:
            option.default = canonical is not None and option.value == canonical

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return

        # Snapshot the selected job family before yielding to async authorization.
        selected_job_family = self.values[0] if self.values else None
        await view._handle_filter_interaction(
            interaction=interaction,
            apply_filter=lambda: view.set_job_filter(job_family=selected_job_family),
        )


class ServerCharactersListView(CharacterRosterView):
    """Paginated server character roster with role filter, job family filter, and character profile dropdowns."""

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
        self.selected_job_family: str | None = None
        self._role_sync_guild: discord.Guild | None = None
        self.role_select: ServerCharactersRoleSelect
        self.job_select: ServerCharactersJobSelect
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

    def _has_filter_controls(self) -> bool:
        """Shows the filter dropdowns whenever the server has at least one registered character."""
        return bool(self._all_entries)

    def _init_extra_controls(self) -> None:
        self.role_select = ServerCharactersRoleSelect()
        self.job_select = ServerCharactersJobSelect()
        self.character_select = CharacterRosterSelect(
            on_capture_message=lambda interaction: self._capture_message(interaction=interaction),
            on_reset_selection=self.reset_selection,
        )

    def _sync_controls(self) -> None:
        super()._sync_controls()
        self.role_select.disabled = self._disabled
        sync_guild = self._role_sync_guild if self._role_sync_guild is not None else self.guild
        self.role_select.sync_selected(role_id=self.selected_role_id, guild=sync_guild)

        self.job_select.disabled = self._disabled
        self.job_select.sync_selected(job_family=self.selected_job_family)

        start, page_entries = self._active_page_slice()
        self.character_select.disabled = self._disabled
        self.character_select.sync_entries(
            entries=page_entries,
            start_index=start + 1,
        )

    def _has_interactive_controls(self) -> bool:
        return self._has_filter_controls() or self.character_select.has_options or super()._has_interactive_controls()

    def _build_action_rows(self) -> list[discord.ui.ActionRow]:
        rows: list[discord.ui.ActionRow] = []
        # Row order: role filter, job family filter, character lookup dropdown, then pagination buttons.
        if self._has_filter_controls():
            rows.append(discord.ui.ActionRow(self.role_select))
            rows.append(discord.ui.ActionRow(self.job_select))
        if self.character_select.has_options:
            rows.append(discord.ui.ActionRow(self.character_select))
        rows.extend(super()._build_action_rows())
        return rows

    async def _handle_filter_interaction(
        self,
        *,
        interaction: discord.Interaction,
        apply_filter: Callable[[], None],
    ) -> None:
        """Authorizes, serializes, applies a filter mutation, and refreshes the roster message."""
        self._capture_message(interaction=interaction)

        # Only the user who invoked the command can change filters on this roster card.
        if not await defer_and_authorize_caller_interaction(
            interaction=interaction,
            author_id=self.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        # Serialize filter mutations and edits with on_timeout so a timeout always wins as the final message state.
        async with self._page_lock:
            if self._disabled or self.is_finished():
                return

            self.view_ctx = self.view_ctx.with_interaction(interaction=interaction)
            apply_filter()
            # Always edit the message even if a selection normalizes to unfiltered so Discord clears the picker UI.
            await edit_view_from_interaction(interaction=interaction, view=self)

    def _apply_filters(self, *, guild: discord.Guild | None = None) -> None:
        """Applies both active role and job family filters (AND semantics) and resets pagination to page 1."""
        resolved_guild = guild if guild is not None else self.guild

        # Phase 1: Start from the full snapshot and narrow by each active filter.
        filtered_entries: tuple[CharacterRosterEntry, ...] = self._all_entries
        if self.selected_role_id is not None:
            filtered_entries = _filter_entries_by_role(
                entries=filtered_entries,
                role_id=self.selected_role_id,
                guild=resolved_guild,
            )
        if self.selected_job_family is not None:
            filtered_entries = _filter_entries_by_job_family(
                entries=filtered_entries,
                job_family=self.selected_job_family,
            )

        # Phase 2: Build header and empty-state text matching the active filter combination.
        if self.selected_role_id is None and self.selected_job_family is None:
            header_text = self._base_header_text
            empty_text = self._base_empty_text
        else:
            header_text = format_server_characters_filtered_header(
                base_header=self._base_header_text,
                role_id=self.selected_role_id,
                job_family=self.selected_job_family,
            )
            empty_text = format_server_characters_empty_text(
                role_id=self.selected_role_id,
                job_family=self.selected_job_family,
            )

        # Phase 3: Temporarily bind resolved_guild so _sync_controls validates role default_values safely.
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

    def set_role_filter(self, *, role: discord.Role | None, guild: discord.Guild | None = None) -> None:
        """Filters the active roster by `role` (clearing or `@everyone` clears the role filter) and resets to page 1."""
        resolved_guild = guild if guild is not None else self.guild
        raw_guild_id = getattr(resolved_guild, "id", None)
        guild_id = raw_guild_id if is_strict_int(raw_guild_id) else None
        self.selected_role_id = _normalize_selected_role_id(role=role, guild_id=guild_id)
        self._apply_filters(guild=resolved_guild)

    def set_job_filter(self, *, job_family: str | None, guild: discord.Guild | None = None) -> None:
        """Filters the active roster by ClassicRank `job_family` (clearing restores all jobs) and resets to page 1."""
        self.selected_job_family = _normalize_selected_job_family(job_family=job_family)
        self._apply_filters(guild=guild)

    async def reset_selection(self) -> None:
        """Clears the selected character dropdown option on the list message without changing the active page."""
        async with self._page_lock:
            if self._disabled or self.is_finished():
                return
            # Re-sync both filter pickers so a deleted role or active job filter stays accurate on edit.
            self.role_select.sync_selected(role_id=self.selected_role_id, guild=self.guild)
            self.job_select.sync_selected(job_family=self.selected_job_family)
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
