import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

import discord

from utils.text import escape_discord_text, normalize_single_line
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    ViewContext,
    ViewContextMixin,
    defer_and_authorize_caller_interaction,
    edit_view_from_interaction,
    safe_edit_layout_view,
)

MAX_USER_DISPLAY_NAME_LENGTH: Final[int] = 16
DEFAULT_ROSTER_PAGE_SIZE: Final[int] = 15
ROSTER_VIEW_TIMEOUT_SECONDS: Final[float] = 300.0
DEFAULT_EMPTY_CHARACTER_LABEL: Final[str] = "*No character registered*"


@dataclass(frozen=True, slots=True)
class CharacterRosterEntry:
    """Single row in a character roster pairing a Discord user with an optional character and level."""

    user_id: int
    display_name: str
    character_name: str | None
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
        max_user_name_length: int = MAX_USER_DISPLAY_NAME_LENGTH,
        show_footer_when_empty: bool = False,
        page_size: int = DEFAULT_ROSTER_PAGE_SIZE,
        is_ephemeral: bool = False,
        interaction: discord.Interaction | None = None,
        timeout: float = ROSTER_VIEW_TIMEOUT_SECONDS,
        context_label: str = "character roster",
    ) -> None:
        if isinstance(page_size, bool) or not isinstance(page_size, int) or page_size <= 0:
            raise ValueError("page_size must be a positive integer")
        if (
            isinstance(max_user_name_length, bool)
            or not isinstance(max_user_name_length, int)
            or max_user_name_length <= 0
        ):
            raise ValueError("max_user_name_length must be a positive integer")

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
        )
        items = build_character_roster_items(
            header_text=self.header_text,
            roster_text=roster_text,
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


def format_user_display_name(
    *,
    user_id: str | int,
    display_name: str | None = None,
    max_length: int = MAX_USER_DISPLAY_NAME_LENGTH,
) -> str:
    """Formats a compact, escaped single-line display name bounded by `max_length`."""
    if isinstance(max_length, bool) or not isinstance(max_length, int) or max_length <= 0:
        raise ValueError("max_length must be positive")
    normalized = normalize_single_line(text=display_name) if display_name is not None else None
    raw_label = normalized if normalized is not None else f"User {user_id}"
    truncated = (
        raw_label if len(raw_label) <= max_length else (f"{raw_label[: max_length - 1]}…" if max_length > 1 else "…")
    )
    escaped = escape_discord_text(text=truncated, escape_brackets=True)
    if len(escaped) <= max_length:
        return escaped
    # Shrink the raw prefix until the escaped output plus ellipsis fits inside max_length.
    for cut in range(len(truncated) - 1, 0, -1):
        candidate = f"{raw_label[:cut]}…" if max_length > 1 else "…"
        escaped_candidate = escape_discord_text(text=candidate, escape_brackets=True)
        if len(escaped_candidate) <= max_length:
            return escaped_candidate
    return "…"


def format_user_profile_link(
    *,
    user_id: str | int,
    display_name: str | None = None,
    max_length: int = MAX_USER_DISPLAY_NAME_LENGTH,
) -> str:
    """Formats a clickable masked Discord profile link `[display_name](https://discord.com/users/{id})`."""
    label = format_user_display_name(
        user_id=user_id,
        display_name=display_name,
        max_length=max_length,
    )
    return f"[{label}](https://discord.com/users/{user_id})"


def format_pagination_footer(
    *,
    page: int,
    total_pages: int,
    total_count: int,
    singular: str,
    plural: str,
) -> str:
    """Formats the compact `-# Page X of Y` footer line for paginated LayoutViews."""
    noun = singular if total_count == 1 else plural
    if total_pages > 1:
        return f"-# Page {page + 1} of {total_pages} • {total_count} {noun}"
    return f"-# {total_count} {noun}"


def format_character_roster_row(
    *,
    user_id: int,
    display_name: str | None,
    character_name: str | None,
    character_level: int | None = None,
    badge: str | None = None,
    empty_character_label: str = DEFAULT_EMPTY_CHARACTER_LABEL,
    max_user_name_length: int = MAX_USER_DISPLAY_NAME_LENGTH,
) -> str:
    """Formats one roster row with masked profile link, optional badge, character name, and level."""
    profile_link = format_user_profile_link(
        user_id=user_id,
        display_name=display_name,
        max_length=max_user_name_length,
    )
    badge_suffix = f" ({badge})" if badge else ""
    if character_name is None:
        char_part = empty_character_label
    else:
        escaped_char = escape_discord_text(text=character_name, escape_brackets=True)
        char_part = f"{escaped_char} (Lv. {character_level})" if character_level is not None else escaped_char
    return f"• {profile_link}{badge_suffix}: {char_part}"


def format_character_roster_entries(
    *,
    entries: Sequence[CharacterRosterEntry],
    empty_text: str,
    heading: str | None = None,
    empty_character_label: str = DEFAULT_EMPTY_CHARACTER_LABEL,
    max_user_name_length: int = MAX_USER_DISPLAY_NAME_LENGTH,
) -> str:
    """Formats a sequence of `CharacterRosterEntry` rows with an optional section heading."""
    if not entries:
        return f"{heading}\n{empty_text}" if heading is not None else empty_text
    rows = [
        format_character_roster_row(
            user_id=entry.user_id,
            display_name=entry.display_name,
            character_name=entry.character_name,
            character_level=entry.character_level,
            badge=entry.badge,
            empty_character_label=empty_character_label,
            max_user_name_length=max_user_name_length,
        )
        for entry in entries
    ]
    body = "\n".join(rows)
    return f"{heading}\n{body}" if heading is not None else body


def build_character_roster_items(
    *,
    header_text: str,
    roster_text: str,
    page: int,
    total_pages: int,
    total_count: int,
    singular: str,
    plural: str,
    action_row: discord.ui.ActionRow | None = None,
    show_footer_when_empty: bool = False,
) -> list[discord.ui.Item]:
    """Builds the ordered Components V2 container items for a paginated character roster card."""
    items: list[discord.ui.Item] = [
        discord.ui.TextDisplay(header_text),
        discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
        discord.ui.TextDisplay(roster_text),
    ]
    if total_count > 0 or show_footer_when_empty:
        items.append(
            discord.ui.TextDisplay(
                format_pagination_footer(
                    page=page,
                    total_pages=total_pages,
                    total_count=total_count,
                    singular=singular,
                    plural=plural,
                )
            )
        )
    if action_row is not None:
        items.extend(
            (
                discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
                action_row,
            )
        )
    return items
