import asyncio
import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

import discord

from data.classicrank.constants import CLASSICRANK_TEXT_FIELD_MAX_LENGTH
from services.classicrank.constants import CLASSICRANK_LIST_SOURCE_FOOTER
from utils.discord_text import escape_discord_text, format_bounded_discord_text
from utils.text import normalize_single_line
from utils.validation import is_strict_int, require_positive_int
from views.components import (
    MAX_DISCORD_SELECT_OPTIONS,
    build_paginated_card_items,
    edit_view_from_interaction,
    safe_edit_layout_view,
)
from views.context import ViewContext, ViewContextMixin
from views.formatting import DISCORD_SELECT_OPTION_TEXT_MAX_LENGTH, format_select_option_text
from views.interaction_auth import CALLER_ONLY_USER_CONTROL_ERROR, defer_and_authorize_caller_interaction

DEFAULT_ROSTER_PAGE_SIZE: Final[int] = 15
ROSTER_VIEW_TIMEOUT_SECONDS: Final[float] = 300.0
DEFAULT_EMPTY_CHARACTER_LABEL: Final[str] = "*No character registered*"
# Non-breaking space keeps exact 1-digit monospace width without being stripped by Discord inline code.
ROSTER_INDEX_PAD_CHAR: Final[str] = "\u00a0"
ROSTER_MIN_INDEX_WIDTH: Final[int] = 2
ROSTER_SELECT_PLACEHOLDER: Final[str] = "View a character..."
ROSTER_SELECT_TEXT_MAX_LENGTH: Final[int] = DISCORD_SELECT_OPTION_TEXT_MAX_LENGTH
MAX_ROSTER_SELECT_OPTIONS: Final[int] = MAX_DISCORD_SELECT_OPTIONS


@dataclass(frozen=True, slots=True)
class CharacterRosterEntry:
    """Single row in a character roster pairing a Discord user with an optional character, job, and level."""

    user_id: int
    display_name: str
    character_name: str | None
    character_job: str | None = None
    character_level: int | None = None
    badge: str | None = None
    character_job_family: str | None = None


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

        # Serialize page/filter mutations and edits with on_timeout so a timeout always wins as the final message state.
        async with view._page_lock:
            if view._disabled or view.is_finished():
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
        show_footer_when_empty: bool = False,
        page_size: int = DEFAULT_ROSTER_PAGE_SIZE,
        is_ephemeral: bool = False,
        interaction: discord.Interaction | None = None,
        timeout: float = ROSTER_VIEW_TIMEOUT_SECONDS,
        context_label: str = "character roster",
    ) -> None:
        require_positive_int(value=page_size, name="page_size")

        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.header_text = header_text
        self.entries: tuple[CharacterRosterEntry, ...] = tuple(entries)
        self.empty_text = empty_text
        self.singular = singular
        self.plural = plural
        self.body_heading = body_heading
        self.empty_character_label = empty_character_label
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
        self._page_lock = asyncio.Lock()

        self.prev_button = _RosterPaginationButton(label="◀ Previous", delta=-1)
        self.next_button = _RosterPaginationButton(label="Next ▶", delta=1)
        self.container: discord.ui.Container
        self._init_extra_controls()
        self._sync_controls()
        self.render_layout()
        # Views without interactive controls (e.g., single-page rosters) stop listening immediately.
        if not self._has_interactive_controls():
            self.stop()

    async def on_timeout(self) -> None:
        """Disables interactive controls and updates the message when the view times out."""
        # Wait for any in-flight interaction edit to finish so the disabled render is always applied last.
        async with self._page_lock:
            self.disable_all()
            self.render_layout()
            await self._safe_edit_view()

    def _active_page_slice(self) -> tuple[int, tuple[CharacterRosterEntry, ...]]:
        start = self.page * self.page_size
        return start, self.entries[start : start + self.page_size]

    async def _safe_edit_view(self) -> None:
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

    def _init_extra_controls(self) -> None:
        """Hook for subclasses to initialize additional interactive controls before rendering."""

    def _sync_controls(self) -> None:
        """Refreshes interactive control states for the active page or disabled state."""
        if self._disabled:
            self.prev_button.disabled = True
            self.next_button.disabled = True
            return
        self.prev_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= self.total_pages - 1

    def _has_interactive_controls(self) -> bool:
        """Returns True when the rendered view has at least one active interactive control."""
        return self.total_pages > 1

    def _build_action_rows(self) -> list[discord.ui.ActionRow]:
        """Returns ordered ActionRows to render at the bottom of the card."""
        if self.total_pages <= 1:
            return []
        return [discord.ui.ActionRow(self.prev_button, self.next_button)]

    def set_entries(
        self,
        *,
        entries: Sequence[CharacterRosterEntry],
        header_text: str | None = None,
        empty_text: str | None = None,
        page: int = 0,
    ) -> None:
        """Replaces the active roster entries, recomputes pagination, syncs controls, and re-renders."""
        self.entries = tuple(entries)
        if header_text is not None:
            self.header_text = header_text
        if empty_text is not None:
            self.empty_text = empty_text
        self.total_count = len(self.entries)
        self.total_pages = max(1, math.ceil(self.total_count / self.page_size))
        self.set_page(page=page)

    def set_page(self, *, page: int) -> None:
        """Clamps and sets the zero-based page index, refreshes controls, and re-renders."""
        self.page = max(0, min(page, self.total_pages - 1))
        self._sync_controls()
        self.render_layout()

    def render_layout(self) -> None:
        """Builds and mounts the Components V2 container for the active page."""
        start, page_entries = self._active_page_slice()
        roster_text = format_character_roster_entries(
            entries=page_entries,
            empty_text=self.empty_text,
            heading=self.body_heading,
            empty_character_label=self.empty_character_label,
            start_index=start + 1,
        )
        extra_footer_lines = (
            (CLASSICRANK_LIST_SOURCE_FOOTER,) if has_character_roster_details(entries=page_entries) else ()
        )
        items = build_paginated_card_items(
            header_text=self.header_text,
            body_text=roster_text,
            page=self.page,
            total_pages=self.total_pages,
            total_count=self.total_count,
            singular=self.singular,
            plural=self.plural,
            action_rows=self._build_action_rows(),
            show_footer_when_empty=self.show_footer_when_empty,
            extra_footer_lines=extra_footer_lines,
        )
        self.container = discord.ui.Container(
            *items,
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def disable_all(self) -> None:
        """Disables all interactive controls."""
        self._disabled = True
        self._sync_controls()


def format_character_roster_details(
    *,
    character_job: str | None,
    character_level: int | None,
    escape_markdown: bool = True,
) -> str | None:
    """Formats optional job and level text for a character roster row or select option."""
    normalized_job = normalize_single_line(text=character_job) if character_job is not None else None
    parts: list[str] = []
    if normalized_job is not None:
        if escape_markdown:
            job_display = format_bounded_discord_text(
                text=normalized_job,
                max_length=CLASSICRANK_TEXT_FIELD_MAX_LENGTH,
                escape_brackets=True,
            )
        elif len(normalized_job) > CLASSICRANK_TEXT_FIELD_MAX_LENGTH:
            job_display = f"{normalized_job[: CLASSICRANK_TEXT_FIELD_MAX_LENGTH - 1]}…"
        else:
            job_display = normalized_job
        if job_display:
            parts.append(job_display)
    if character_level is not None:
        parts.append(f"Lv. {character_level}")
    return " ".join(parts) if parts else None


def has_character_roster_details(*, entries: Sequence[CharacterRosterEntry]) -> bool:
    """Returns True when any entry with a character name also displays ClassicRank job or level details."""
    for entry in entries:
        if entry.character_name is None or normalize_single_line(text=entry.character_name) is None:
            continue
        if (
            format_character_roster_details(
                character_job=entry.character_job,
                character_level=entry.character_level,
            )
            is not None
        ):
            return True
    return False


def compute_roster_index_width(*, start_index: int, count: int) -> int:
    """Computes the minimum inline-code digit width covering `count` rows starting at `start_index`."""
    resolved_start = require_positive_int(value=start_index, name="start_index")
    if not is_strict_int(count) or count <= 0:
        return max(ROSTER_MIN_INDEX_WIDTH, len(str(resolved_start)))
    return max(ROSTER_MIN_INDEX_WIDTH, len(str(resolved_start + count - 1)))


def format_roster_index_code(*, index: int, index_width: int | None = None) -> str:
    """Formats a right-aligned row index inside inline code padded with non-breaking spaces."""
    row_index = require_positive_int(value=index, name="index")
    base_width = (
        require_positive_int(value=index_width, name="index_width")
        if index_width is not None
        else ROSTER_MIN_INDEX_WIDTH
    )
    width = max(base_width, len(str(row_index)))
    padded_index = str(row_index).rjust(width, ROSTER_INDEX_PAD_CHAR)
    return f"`{padded_index}`"


def format_character_roster_row(
    *,
    user_id: int,
    character_name: str | None,
    character_job: str | None = None,
    character_level: int | None = None,
    badge: str | None = None,
    index: int = 1,
    index_width: int | None = None,
    empty_character_label: str = DEFAULT_EMPTY_CHARACTER_LABEL,
) -> str:
    """Formats one code-numbered two-line roster row with character first and owner mention indented below."""
    index_code = format_roster_index_code(index=index, index_width=index_width)
    # Subtract the two surrounding backticks to keep line 2's spacer aligned with line 1's index width.
    width = len(index_code) - 2

    # Line 1: Right-aligned inline code number (non-breaking space padding) + character name, job, and level.
    normalized_char = normalize_single_line(text=character_name) if character_name is not None else None
    if normalized_char is None:
        top_text = empty_character_label
    else:
        escaped_char = escape_discord_text(text=normalized_char, escape_brackets=True)
        details = format_character_roster_details(
            character_job=character_job,
            character_level=character_level,
        )
        top_text = f"**{escaped_char}** • {details}" if details is not None else f"**{escaped_char}**"
    header_line = f"{index_code} {top_text}"

    # Line 2: Code-block indent matching line 1's index width + non-pinging Discord user mention + optional role badge.
    detail_indent = f"`{ROSTER_INDEX_PAD_CHAR * width}` "
    user_mention = f"<@{user_id}>"
    normalized_badge = normalize_single_line(text=badge) if badge is not None else None
    badge_suffix = (
        f" ({escape_discord_text(text=normalized_badge, escape_brackets=True)})" if normalized_badge is not None else ""
    )
    return f"{header_line}\n{detail_indent}{user_mention}{badge_suffix}"


def format_character_roster_entries(
    *,
    entries: Sequence[CharacterRosterEntry],
    empty_text: str,
    heading: str | None = None,
    empty_character_label: str = DEFAULT_EMPTY_CHARACTER_LABEL,
    start_index: int = 1,
) -> str:
    """Formats a sequence of `CharacterRosterEntry` rows with uniform code-block number alignment."""
    resolved_start = require_positive_int(value=start_index, name="start_index")
    if not entries:
        return f"{heading}\n{empty_text}" if heading is not None else empty_text

    # Pad all index numbers on the current page to at least ROSTER_MIN_INDEX_WIDTH or the widest index.
    index_width = compute_roster_index_width(start_index=resolved_start, count=len(entries))
    rows = [
        format_character_roster_row(
            user_id=entry.user_id,
            character_name=entry.character_name,
            character_job=entry.character_job,
            character_level=entry.character_level,
            badge=entry.badge,
            index=row_index,
            index_width=index_width,
            empty_character_label=empty_character_label,
        )
        for row_index, entry in enumerate(entries, start=resolved_start)
    ]
    body = "\n".join(rows)
    return f"{heading}\n{body}" if heading is not None else body


def format_character_roster_select_option(
    *,
    entry: CharacterRosterEntry,
    row_index: int,
) -> discord.SelectOption:
    """Formats one 2-line SelectOption matching a character roster row."""
    resolved_row_index = require_positive_int(value=row_index, name="row_index")
    raw_char = normalize_single_line(text=entry.character_name) if entry.character_name is not None else None
    char_label = raw_char or f"Character {resolved_row_index}"
    details = format_character_roster_details(
        character_job=entry.character_job,
        character_level=entry.character_level,
        escape_markdown=False,
    )
    raw_label = (
        f"#{resolved_row_index} {char_label} • {details}"
        if details is not None
        else f"#{resolved_row_index} {char_label}"
    )
    label = format_select_option_text(
        text=raw_label,
        fallback=f"#{resolved_row_index} Character {resolved_row_index}",
        max_length=ROSTER_SELECT_TEXT_MAX_LENGTH,
    )

    # SelectOption descriptions render plain text only, so use the user's plain display name.
    owner_label = normalize_single_line(text=entry.display_name) or f"User {entry.user_id}"
    normalized_badge = normalize_single_line(text=entry.badge) if entry.badge is not None else None
    raw_description = f"{owner_label} ({normalized_badge})" if normalized_badge is not None else owner_label
    description = format_select_option_text(
        text=raw_description,
        fallback=f"User {entry.user_id}",
        max_length=ROSTER_SELECT_TEXT_MAX_LENGTH,
    )
    return discord.SelectOption(
        label=label,
        value=str(resolved_row_index - 1),
        description=description,
    )


def build_character_roster_select_options(
    *,
    entries: Sequence[CharacterRosterEntry],
    start_index: int = 1,
) -> tuple[list[discord.SelectOption], dict[str, str]]:
    """Builds up to 25 SelectOptions and a `{value: character_name}` lookup map for registered entries."""
    resolved_start = require_positive_int(value=start_index, name="start_index")
    options: list[discord.SelectOption] = []
    character_names_by_value: dict[str, str] = {}

    for offset, entry in enumerate(entries):
        normalized_name = normalize_single_line(text=entry.character_name) if entry.character_name is not None else None
        if normalized_name is None:
            continue
        row_index = resolved_start + offset
        option = format_character_roster_select_option(
            entry=entry,
            row_index=row_index,
        )
        options.append(option)
        character_names_by_value[option.value] = normalized_name
        if len(options) >= MAX_ROSTER_SELECT_OPTIONS:
            break

    return options, character_names_by_value
