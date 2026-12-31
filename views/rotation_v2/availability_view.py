"""Caller-only paginated LayoutView displaying rotation v2 member availability."""

import asyncio
import math
from collections.abc import Mapping

import discord

from services.availability.types import require_positive_int
from services.classicrank.constants import CLASSICRANK_LIST_SOURCE_FOOTER
from services.rotation_v2.queries import RotationAvailabilityResult
from utils.interactions import DeferredNoticeMode
from views.components import build_paginated_card_items, safe_edit_layout_view
from views.context import ViewContext, ViewContextMixin
from views.interaction_auth import CALLER_ONLY_USER_CONTROL_ERROR, defer_and_authorize_caller_interaction
from views.rotation_v2.common import safe_edit_view_from_interaction
from views.rotation_v2.formatting.cards import (
    format_rotation_availability_body,
    format_rotation_availability_header,
)
from views.rotation_v2.formatting.common import ROTATION_VIEW_TIMEOUT_SECONDS


class _RotationAvailabilityPaginationButton(discord.ui.Button["RotationAvailabilityView"]):
    def __init__(self, *, label: str, delta: int) -> None:
        super().__init__(label=label, style=discord.ButtonStyle.secondary)
        self.delta = delta

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        if not view.is_ephemeral and view.message is None and interaction.message is not None:
            view.message = interaction.message

        if not await defer_and_authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
            deferred_mode=DeferredNoticeMode.MESSAGE_UPDATE,
        ):
            return

        await view._change_page(interaction=interaction, delta=self.delta)


class RotationAvailabilityView(ViewContextMixin, discord.ui.LayoutView):
    """Caller-only paginated LayoutView displaying rotation roster members available at a time."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        result: RotationAvailabilityResult,
        display_names: Mapping[str, str] | None = None,
        page_size: int = 10,
        is_ephemeral: bool = False,
        interaction: discord.Interaction | None = None,
        timeout: float = ROTATION_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        size = require_positive_int(value=page_size, name="page_size")
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.result = result
        self.display_names: dict[str, str] = dict(display_names) if display_names is not None else {}
        self.page_size = size
        self.is_ephemeral = is_ephemeral
        self.interaction = interaction
        self.total_pages = max(1, math.ceil(len(result.entries) / size))
        self.page = 0
        self.message: discord.Message | None = None
        self._disabled = False
        self._update_lock = asyncio.Lock()

        self.prev_button = _RotationAvailabilityPaginationButton(label="◀ Previous", delta=-1)
        self.next_button = _RotationAvailabilityPaginationButton(label="Next ▶", delta=1)
        self.container: discord.ui.Container
        self._sync_buttons()
        self.render_layout()
        if self.total_pages <= 1:
            self.stop()

    def _sync_buttons(self) -> None:
        if self._disabled:
            self.prev_button.disabled = True
            self.next_button.disabled = True
            return
        self.prev_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= self.total_pages - 1

    async def _change_page(self, *, interaction: discord.Interaction, delta: int) -> None:
        # Serialize pagination updates with on_timeout so an in-flight click cannot re-enable timed-out buttons.
        async with self._update_lock:
            if self._disabled or self.is_finished():
                return
            target_page = max(0, min(self.page + delta, self.total_pages - 1))
            if target_page == self.page:
                return
            self.set_page(page=target_page)
            await safe_edit_view_from_interaction(
                interaction=interaction,
                view=self,
                context_label="rotation availability",
            )

    def set_page(self, *, page: int) -> None:
        """Updates the active zero-based page index, syncs pagination buttons, and re-renders."""
        self.page = max(0, min(page, self.total_pages - 1))
        self._sync_buttons()
        self.render_layout()

    def render_layout(self) -> None:
        """Rebuilds the Components V2 container for the active page."""
        start = self.page * self.page_size
        page_entries = self.result.entries[start : start + self.page_size]
        # Only display the ClassicRank attribution footer when a row on this page shows a fetched level.
        extra_footer_lines = (
            (CLASSICRANK_LIST_SOURCE_FOOTER,)
            if any(entry.character_level is not None for entry in page_entries)
            else ()
        )
        items = build_paginated_card_items(
            header_text=format_rotation_availability_header(result=self.result),
            body_text=format_rotation_availability_body(
                result=self.result,
                display_names=self.display_names,
                page=self.page,
                page_size=self.page_size,
            ),
            page=self.page,
            total_pages=self.total_pages,
            total_count=len(self.result.entries),
            singular="available member",
            plural="available members",
            action_row=discord.ui.ActionRow(self.prev_button, self.next_button) if self.total_pages > 1 else None,
            show_footer_when_empty=False,
            extra_footer_lines=extra_footer_lines,
        )

        self.container = discord.ui.Container(
            *items,
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def disable_all(self) -> None:
        """Disables all interactive pagination controls."""
        self._disabled = True
        self._sync_buttons()

    async def on_timeout(self) -> None:
        """Disables pagination controls on the published message when the view times out."""
        async with self._update_lock:
            if self._disabled:
                return
            self.disable_all()
            self.render_layout()
            await safe_edit_layout_view(
                view=self,
                is_ephemeral=self.is_ephemeral,
                message=self.message,
                interaction=self.interaction,
                context_label="rotation availability",
            )
