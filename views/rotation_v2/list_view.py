"""Caller-only paginated LayoutView displaying rotation v2 server listings."""

import asyncio
import logging

import discord

from data.rotation_v2.types import RotationListPage
from services.rotation_v2.queries import list_rotations
from utils.constants import GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from utils.validation import is_strict_int
from views.components import build_paginated_card_items, safe_edit_layout_view
from views.context import ViewContext, ViewContextMixin
from views.formatting import sanitize_db_error_message
from views.interaction_auth import CALLER_ONLY_USER_CONTROL_ERROR, defer_and_authorize_caller_interaction
from views.rotation_v2.common import safe_edit_view_from_interaction
from views.rotation_v2.formatting.cards import format_rotation_list_body
from views.rotation_v2.formatting.common import ROTATION_VIEW_TIMEOUT_SECONDS

logger = logging.getLogger(__name__)


class _RotationListPaginationButton(discord.ui.Button["RotationListView"]):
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
        ):
            return

        await view._load_page(interaction=interaction, delta=self.delta)


class RotationListView(ViewContextMixin, discord.ui.LayoutView):
    """Caller-only paginated LayoutView displaying server rotations sorted alphabetically by alias."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        list_page: RotationListPage,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        timeout: float = ROTATION_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        if not is_strict_int(list_page.page_size) or list_page.page_size <= 0:
            raise ValueError("page_size must be a positive integer")
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.list_page = list_page
        self.is_ephemeral = is_ephemeral
        self.interaction = interaction
        self.page_size = list_page.page_size
        self.total_pages = list_page.total_pages
        self.page = list_page.page
        self.message: discord.Message | None = None
        self._disabled = False
        self._update_lock = asyncio.Lock()

        self.prev_button = _RotationListPaginationButton(label="◀ Previous", delta=-1)
        self.next_button = _RotationListPaginationButton(label="Next ▶", delta=1)
        self.container: discord.ui.Container
        self._sync_buttons()
        self.render_list_layout()
        if self.total_pages <= 1:
            self.stop()

    def _sync_buttons(self) -> None:
        if self._disabled:
            self.prev_button.disabled = True
            self.next_button.disabled = True
            return
        self.prev_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= self.total_pages - 1

    async def _load_page(self, *, interaction: discord.Interaction, delta: int) -> None:
        # Serialize pagination reloads with on_timeout so slower page edits cannot resurrect controls.
        async with self._update_lock:
            if self._disabled or self.is_finished():
                return
            target_page = max(0, min(self.page + delta, self.total_pages - 1))
            if target_page == self.page:
                return

            ctx = self.sync_guild_context(interaction=interaction)
            try:
                list_page = await list_rotations(
                    server_id=ctx.guild_id,
                    page=target_page,
                    page_size=self.page_size,
                )
            except Exception as err:
                logger.exception("Failed to load rotation v2 list page %s in server %s", target_page, ctx.guild_id)
                await send_ephemeral_notice(
                    interaction=interaction,
                    message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
                )
                return

            if self._disabled or self.is_finished():
                return
            self.set_page_data(list_page=list_page)
            await safe_edit_view_from_interaction(
                interaction=interaction,
                view=self,
                context_label="rotation list",
            )

    def set_page_data(self, *, list_page: RotationListPage) -> None:
        """Updates the active page slice, refreshes button states, and re-renders."""
        self.list_page = list_page
        self.page_size = list_page.page_size
        self.total_pages = list_page.total_pages
        self.page = list_page.page
        self._sync_buttons()
        self.render_list_layout()
        if self.total_pages <= 1:
            self.stop()

    def render_list_layout(self) -> None:
        """Builds and mounts the Components V2 container for the active page."""
        items = build_paginated_card_items(
            header_text="## Rotation List",
            body_text=format_rotation_list_body(list_page=self.list_page),
            page=self.page,
            total_pages=self.total_pages,
            total_count=self.list_page.total_count,
            singular="rotation",
            plural="rotations",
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

    async def on_timeout(self) -> None:
        """Disables controls and updates the message when the view times out."""
        async with self._update_lock:
            if self._disabled:
                return
            self.disable_all()
            self.render_list_layout()
            await safe_edit_layout_view(
                view=self,
                is_ephemeral=self.is_ephemeral,
                message=self.message,
                interaction=self.interaction,
                context_label="rotation list",
            )
