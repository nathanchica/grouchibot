import asyncio
import math

import discord

from services.user_characters.types import UnregisteredServerMemberEntry, UnregisteredServerMembersSnapshot
from utils.validation import require_positive_int
from views.components import build_paginated_card_items, edit_view_from_interaction, safe_edit_layout_view
from views.context import ViewContext, ViewContextMixin
from views.interaction_auth import defer_and_authorize_admin_interaction
from views.user_characters.formatting import (
    UNREGISTERED_MEMBERS_PAGE_SIZE,
    UNREGISTERED_MEMBERS_TIMEOUT_SECONDS,
    format_unregistered_members_body,
    format_unregistered_members_empty_text,
    format_unregistered_members_header,
)


class _UnregisteredMembersPaginationButton(discord.ui.Button["UnregisteredMembersListView"]):
    def __init__(self, *, label: str, delta: int) -> None:
        super().__init__(label=label, style=discord.ButtonStyle.secondary)
        self.delta = delta

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        # Require the original invoking admin (with live admin re-check) to turn pages.
        if not await defer_and_authorize_admin_interaction(
            interaction=interaction,
            author_id=view.author_id,
        ):
            return
        # Serialize page mutations and edits with on_timeout so a timeout always wins as the final message state.
        async with view._page_lock:
            if view._disabled or view.is_finished():
                return

            target_page = max(0, min(view.page + self.delta, view.total_pages - 1))
            if target_page == view.page:
                return

            view.set_page(page=target_page)
            await edit_view_from_interaction(interaction=interaction, view=view)


class UnregisteredMembersListView(ViewContextMixin, discord.ui.LayoutView):
    """Admin-only paginated LayoutView listing server members without a registered character."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        snapshot: UnregisteredServerMembersSnapshot,
        page_size: int = UNREGISTERED_MEMBERS_PAGE_SIZE,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        timeout: float = UNREGISTERED_MEMBERS_TIMEOUT_SECONDS,
    ) -> None:
        require_positive_int(value=page_size, name="page_size")

        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.snapshot = snapshot
        self.entries = snapshot.entries
        self.page_size = page_size
        self.is_ephemeral = is_ephemeral
        self.interaction = interaction
        self.total_count = len(self.entries)
        self.total_pages = max(1, math.ceil(self.total_count / page_size))
        self.page = 0
        self.message: discord.Message | None = None
        self._disabled = False
        self._page_lock = asyncio.Lock()

        self.prev_button = _UnregisteredMembersPaginationButton(label="◀ Previous", delta=-1)
        self.next_button = _UnregisteredMembersPaginationButton(label="Next ▶", delta=1)
        self.container: discord.ui.Container
        self._sync_buttons()
        self.render_layout()
        # Single-page results render no pagination controls, so stop listening immediately.
        if self.total_pages <= 1:
            self.stop()

    async def on_timeout(self) -> None:
        """Disables pagination controls and updates the message when the view times out."""
        # Wait for any in-flight pagination edit to finish so the disabled render is always applied last.
        async with self._page_lock:
            self.disable_all()
            self.render_layout()
            await safe_edit_layout_view(
                view=self,
                is_ephemeral=self.is_ephemeral,
                message=self.message,
                interaction=self.interaction,
                context_label="unregistered members list",
            )

    def _active_page_slice(self) -> tuple[int, tuple[UnregisteredServerMemberEntry, ...]]:
        start = self.page * self.page_size
        return start, self.entries[start : start + self.page_size]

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

    def set_page(self, *, page: int) -> None:
        """Clamps and sets the zero-based page index, syncs buttons, and re-renders."""
        self.page = max(0, min(page, self.total_pages - 1))
        self._sync_buttons()
        self.render_layout()

    def render_layout(self) -> None:
        """Builds and mounts the Components V2 container for the active page."""
        start, page_entries = self._active_page_slice()
        empty_text = format_unregistered_members_empty_text(
            role_id=self.snapshot.role_id,
            eligible_member_count=self.snapshot.eligible_member_count,
            member_cache_incomplete=self.snapshot.member_cache_incomplete,
        )
        body_text = format_unregistered_members_body(
            entries=page_entries,
            empty_text=empty_text,
            start_index=start + 1,
        )
        items = build_paginated_card_items(
            header_text=format_unregistered_members_header(
                role_id=self.snapshot.role_id,
                member_cache_incomplete=self.snapshot.member_cache_incomplete,
            ),
            body_text=body_text,
            page=self.page,
            total_pages=self.total_pages,
            total_count=self.total_count,
            singular="member",
            plural="members",
            action_row=discord.ui.ActionRow(self.prev_button, self.next_button) if self.total_pages > 1 else None,
            show_footer_when_empty=False,
        )
        self.container = discord.ui.Container(
            *items,
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def disable_all(self) -> None:
        """Disables pagination buttons."""
        self._disabled = True
        self._sync_buttons()
