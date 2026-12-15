import logging

import discord

from data.rotation.types import RotationListPage
from services.rotation.rotations import load_server_rotations_page
from utils.constants import GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    ViewContext,
    ViewContextMixin,
    defer_and_authorize_caller_interaction,
    edit_view_from_interaction,
    safe_edit_layout_view,
    sanitize_db_error_message,
)
from views.rotation.formatting.cards import format_rotation_list_body
from views.rotation.formatting.common import (
    ROTATION_VIEW_TIMEOUT_SECONDS,
    format_rotation_pagination_footer,
)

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

        target_page = max(0, min(view.page + self.delta, view.total_pages - 1))
        if target_page == view.page:
            return

        ctx = view.sync_guild_context(interaction=interaction)
        try:
            data = await load_server_rotations_page(
                ctx=ctx,
                page=target_page,
                page_size=view.page_size,
            )
        except Exception as err:
            logger.exception("Failed to load rotation list page %s in server %s", target_page, ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        view.set_page_data(list_page=data.page)
        await edit_view_from_interaction(interaction=interaction, view=view)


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
        if isinstance(list_page.page_size, bool) or list_page.page_size <= 0:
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

    def set_page_data(self, *, list_page: RotationListPage) -> None:
        """Updates the active page slice, refreshes button states, and re-renders."""
        self.list_page = list_page
        self.page_size = list_page.page_size
        self.total_pages = list_page.total_pages
        self.page = list_page.page
        self._sync_buttons()
        self.render_list_layout()

    def render_list_layout(self) -> None:
        """Builds and mounts the Components V2 container for the active page."""
        items: list[discord.ui.Item] = [
            discord.ui.TextDisplay("## Rotation List"),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay(format_rotation_list_body(list_page=self.list_page)),
        ]
        if self.list_page.total_count > 0:
            items.append(
                discord.ui.TextDisplay(
                    format_rotation_pagination_footer(
                        page=self.page,
                        total_pages=self.total_pages,
                        total_count=self.list_page.total_count,
                        singular="rotation",
                        plural="rotations",
                    )
                )
            )
        if self.total_pages > 1:
            items.extend(
                [
                    discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
                    discord.ui.ActionRow(self.prev_button, self.next_button),
                ]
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
        self.disable_all()
        self.render_list_layout()
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="rotation list",
        )
