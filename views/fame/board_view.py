import logging
from collections.abc import Mapping
from typing import Final

import discord

from db.fame import FameBoardPage, get_server_fame_board_page
from services.fame.common import load_server_fame_board_page
from utils.constants import GENERIC_ERROR
from utils.experimentation import FeatureFlag, is_feature_enabled
from utils.interactions import send_ephemeral_notice
from utils.user import resolve_display_names
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    ViewContext,
    ViewContextMixin,
    authorize_caller_interaction,
    sanitize_db_error_message,
)
from views.fame.formatting import build_fame_board_table_embed

logger = logging.getLogger(__name__)

FAME_BOARD_TIMEOUT_SECONDS: Final[int] = 300


class _PaginationButton(discord.ui.Button["FameBoardView"]):
    def __init__(self, *, label: str, delta: int) -> None:
        super().__init__(label=label, style=discord.ButtonStyle.secondary)
        self.delta = delta

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return

        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            db=view.db,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        target_page = max(0, min(view.page + self.delta, view.total_pages - 1))
        if target_page == view.page:
            await interaction.response.defer()
            return

        ctx = view.sync_guild_context(interaction=interaction)

        await interaction.response.defer()
        try:
            if is_feature_enabled(FeatureFlag.USE_POSTGRES):
                new_board_page = await load_server_fame_board_page(
                    db=ctx.db,
                    server_id=ctx.server_id,
                    page=target_page,
                    page_size=view.page_size,
                    curr_time=ctx.now,
                )
            else:
                new_board_page = await get_server_fame_board_page(
                    db=ctx.db,
                    server_id=ctx.server_id,
                    page=target_page,
                    page_size=view.page_size,
                )
        except Exception as err:
            logger.exception("Failed to load fame board page %s in server %s", target_page, ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        resolved_names = await resolve_display_names(
            guild=ctx.guild,
            bot=ctx.bot,
            user_ids=[entry.user_id for entry in new_board_page.entries],
            existing=view.display_names,
        )
        view.display_names.update(resolved_names)
        view.set_page_data(board_page=new_board_page)
        await interaction.edit_original_response(embed=view.build_current_embed(), view=view)


class FameBoardView(ViewContextMixin, discord.ui.View):
    """Caller-only paginated view loading each server fame board page on demand."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        board_page: FameBoardPage,
        display_names: Mapping[str, str] | None = None,
        timeout: float = FAME_BOARD_TIMEOUT_SECONDS,
    ) -> None:
        if board_page.page_size <= 0:
            raise ValueError("page_size must be positive")
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.board_page = board_page
        self.display_names: dict[str, str] = dict(display_names) if display_names is not None else {}
        self.page_size = board_page.page_size
        self.total_pages = board_page.total_pages
        self.page = board_page.page
        self.message: discord.Message | None = None

        self.prev_button = _PaginationButton(label="◀ Previous", delta=-1)
        self.next_button = _PaginationButton(label="Next ▶", delta=1)
        self.add_item(self.prev_button)
        self.add_item(self.next_button)
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.prev_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= self.total_pages - 1

    def set_page_data(self, *, board_page: FameBoardPage) -> None:
        self.board_page = board_page
        self.page_size = board_page.page_size
        self.total_pages = board_page.total_pages
        self.page = board_page.page
        self._sync_buttons()

    def build_current_embed(self) -> discord.Embed:
        return build_fame_board_table_embed(
            entries=self.board_page.entries,
            display_names=self.display_names,
            embed_color=self.embed_color,
            guild=self.guild,
            page=self.board_page.page,
            page_size=self.board_page.page_size,
            total_count=self.board_page.total_count,
        )

    def disable_all(self) -> None:
        self.prev_button.disabled = True
        self.next_button.disabled = True

    async def on_timeout(self) -> None:
        self.disable_all()
        if self.message is None:
            return
        try:
            await self.message.edit(view=self)
        except (discord.NotFound, discord.HTTPException):
            logger.debug("Could not edit timed-out fame board message %s", getattr(self.message, "id", None))
