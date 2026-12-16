import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

import discord

from data.classicrank.constants import CLASSICRANK_TEXT_FIELD_MAX_LENGTH
from utils.text import escape_discord_text, format_bounded_discord_text, normalize_single_line
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    ViewContext,
    ViewContextMixin,
    build_paginated_card_items,
    defer_and_authorize_caller_interaction,
    edit_view_from_interaction,
    format_user_profile_link,
    require_positive_int,
    safe_edit_layout_view,
)

DEFAULT_ROSTER_PAGE_SIZE: Final[int] = 15
ROSTER_VIEW_TIMEOUT_SECONDS: Final[float] = 300.0
DEFAULT_EMPTY_CHARACTER_LABEL: Final[str] = "*No character registered*"
MAX_ROSTER_USER_DISPLAY_NAME_LENGTH: Final[int] = 32
# Discord strips leading ASCII spaces; an en-space gives a tighter indent under numbered prefixes
# and prevents block-markdown triggers (`-`, `#`, `>`) at the start of line 2.
ROSTER_DETAIL_INDENT: Final[str] = "\u2002"


@dataclass(frozen=True, slots=True)
class CharacterRosterEntry:
    """Single row in a character roster pairing a Discord user with an optional character, job, and level."""

    user_id: int
    display_name: str
    character_name: str | None
    character_job: str | None = None
    character_level: int | None = None
    badge: str | None = None


class _RosterPaginationButton(discord.ui.Button["CharacterRosterView"]):
    def __init__(self, *, label: str, delta: int) -> None:
        super().__init__(label=label, style=discord.ButtonStyle.secondary)
        self.delta = delta

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        # Only the user who invoked the command can flip pages on this roster card.
        if not await defer_and_authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        target_page = max(0, min(view.page + self.delta, view.total_pages - 1))
        if target_page == view.page:
            return

        view.set_page(page=target_page)
        await edit_view_from_interaction(interaction=interaction, view=view)


class CharacterRosterView(ViewContextMixin, discord.ui.LayoutView):
    """Caller-only paginated LayoutView displaying Discord users and their characters."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        header_text: str,
        entries: Sequence[CharacterRosterEntry],
        empty_text: str,
        singular: str = "character",
        plural: str = "characters",
        body_heading: str | None = None,
        empty_character_label: str = DEFAULT_EMPTY_CHARACTER_LABEL,
        max_user_name_length: int = MAX_ROSTER_USER_DISPLAY_NAME_LENGTH,
        show_footer_when_empty: bool = False,
        page_size: int = DEFAULT_ROSTER_PAGE_SIZE,
        is_ephemeral: bool = False,
        interaction: discord.Interaction | None = None,
        timeout: float = ROSTER_VIEW_TIMEOUT_SECONDS,
        context_label: str = "character roster",
    ) -> None:
        require_positive_int(value=page_size, name="page_size")
        require_positive_int(value=max_user_name_length, name="max_user_name_length")

        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.header_text = header_text
        self.entries: tuple[CharacterRosterEntry, ...] = tuple(entries)
        self.empty_text = empty_text
        self.singular = singular
        self.plural = plural
        self.body_heading = body_heading
        self.empty_character_label = empty_character_label
        self.max_user_name_length = max_user_name_length
        self.show_footer_when_empty = show_footer_when_empty
        self.page_size = page_size
        self.is_ephemeral = is_ephemeral
        self.interaction = interaction
        self._context_label = context_label

        self.total_count = len(self.entries)
        self.total_pages = max(1, math.ceil(self.total_count / page_size))
        self.page = 0
        self.message: discord.Message | None = None
        self._disabled = False

        self.prev_button = _RosterPaginationButton(label="◀ Previous", delta=-1)
        self.next_button = _RosterPaginationButton(label="Next ▶", delta=1)
        self.container: discord.ui.Container
        self._sync_buttons()
        self.render_layout()
        # Single-page rosters have no interactive controls, so stop listening immediately.
        if self.total_pages <= 1:
            self.stop()

    async def on_timeout(self) -> None:
        """Disables pagination controls and updates the message when the view times out."""
        self.disable_all()
        self.render_layout()
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label=self._context_label,
        )

    def _capture_message(self, *, interaction: discord.Interaction) -> None:
        if not self.is_ephemeral and self.message is None and interaction.message is not None:
            self.message = interaction.message

    def _sync_buttons(self) -> None:
        if self._disabled:
            self.prev_button.disabled = True
            self.next_button.disabled = True
            return
        self.prev_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= self.total_pages - 1

    def _build_action_row(self) -> discord.ui.ActionRow | None:
        if self.total_pages <= 1:
            return None
        return discord.ui.ActionRow(self.prev_button, self.next_button)

    def set_page(self, *, page: int) -> None:
        """Clamps and sets the zero-based page index, refreshes buttons, and re-renders."""
        self.page = max(0, min(page, self.total_pages - 1))
        self._sync_buttons()
        self.render_layout()

    def render_layout(self) -> None:
        """Builds and mounts the Components V2 container for the active page."""
        start = self.page * self.page_size
        page_entries = self.entries[start : start + self.page_size]
        roster_text = format_character_roster_entries(
            entries=page_entries,
            empty_text=self.empty_text,
            heading=self.body_heading,
            empty_character_label=self.empty_character_label,
            max_user_name_length=self.max_user_name_length,
            start_index=start + 1,
        )
        items = build_paginated_card_items(
            header_text=self.header_text,
            body_text=roster_text,
            page=self.page,
            total_pages=self.total_pages,
            total_count=self.total_count,
            singular=self.singular,
            plural=self.plural,
            action_row=self._build_action_row(),
            show_footer_when_empty=self.show_footer_when_empty,
        )
        self.container = discord.ui.Container(
            *items,
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def disable_all(self) -> None:
        """Disables all pagination buttons."""
        self._disabled = True
        self._sync_buttons()


def _format_character_roster_details(
    *,
    character_job: str | None,
    character_level: int | None,
) -> str | None:
    """Formats optional escaped job and level text for the second line of a roster row."""
    normalized_job = normalize_single_line(text=character_job) if isinstance(character_job, str) else None
    parts: list[str] = []
    if normalized_job is not None:
        job_display = format_bounded_discord_text(
            text=normalized_job,
            max_length=CLASSICRANK_TEXT_FIELD_MAX_LENGTH,
            escape_brackets=True,
        )
        if job_display:
            parts.append(job_display)
    if character_level is not None:
        parts.append(f"Lv. {character_level}")
    return " ".join(parts) if parts else None


def format_character_roster_row(
    *,
    user_id: int,
    display_name: str | None,
    character_name: str | None,
    character_job: str | None = None,
    character_level: int | None = None,
    badge: str | None = None,
    index: int = 1,
    empty_character_label: str = DEFAULT_EMPTY_CHARACTER_LABEL,
    max_user_name_length: int = MAX_ROSTER_USER_DISPLAY_NAME_LENGTH,
) -> str:
    """Formats one numbered two-line roster row with masked profile link on line 1 and character details on line 2."""
    row_index = require_positive_int(value=index, name="index")
    profile_link = format_user_profile_link(
        user_id=user_id,
        display_name=display_name,
        max_length=max_user_name_length,
    )
    normalized_badge = normalize_single_line(text=badge) if badge is not None else None
    badge_suffix = (
        f" ({escape_discord_text(text=normalized_badge, escape_brackets=True)})" if normalized_badge is not None else ""
    )
    # Line 1: Numbered Discord profile link with optional role badge.
    header_line = f"**{row_index}.** {profile_link}{badge_suffix}"

    # Line 2: Indented character name with optional bullet-separated job and level, or empty-state label.
    if character_name is None:
        detail_text = empty_character_label
    else:
        escaped_char = escape_discord_text(text=character_name, escape_brackets=True)
        details = _format_character_roster_details(
            character_job=character_job,
            character_level=character_level,
        )
        detail_text = f"{escaped_char} • {details}" if details is not None else escaped_char
    return f"{header_line}\n{ROSTER_DETAIL_INDENT}{detail_text}"


def format_character_roster_entries(
    *,
    entries: Sequence[CharacterRosterEntry],
    empty_text: str,
    heading: str | None = None,
    empty_character_label: str = DEFAULT_EMPTY_CHARACTER_LABEL,
    max_user_name_length: int = MAX_ROSTER_USER_DISPLAY_NAME_LENGTH,
    start_index: int = 1,
) -> str:
    """Formats a sequence of `CharacterRosterEntry` rows with an optional section heading."""
    resolved_start = require_positive_int(value=start_index, name="start_index")
    if not entries:
        return f"{heading}\n{empty_text}" if heading is not None else empty_text
    rows = [
        format_character_roster_row(
            user_id=entry.user_id,
            display_name=entry.display_name,
            character_name=entry.character_name,
            character_job=entry.character_job,
            character_level=entry.character_level,
            badge=entry.badge,
            index=row_index,
            empty_character_label=empty_character_label,
            max_user_name_length=max_user_name_length,
        )
        for row_index, entry in enumerate(entries, start=resolved_start)
    ]
    body = "\n".join(rows)
    return f"{heading}\n{body}" if heading is not None else body
