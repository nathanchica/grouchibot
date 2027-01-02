import asyncio
import logging
from collections.abc import Mapping
from typing import Final

import discord

from domain.fame.models import UserFameTotalsPage
from services.fame.common import load_server_fame_board_page
from utils.constants import GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from utils.user import ResolvedUserProfile, resolve_user_profiles
from views.context import ViewContext, ViewContextMixin
from views.fame.board_image import FameBoardPayload, build_fame_board_payload
from views.formatting import sanitize_db_error_message
from views.interaction_auth import CALLER_ONLY_USER_CONTROL_ERROR, defer_and_authorize_caller_interaction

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

        if not await defer_and_authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        async with view._page_lock:
            if view.is_finished():
                return

            target_page = max(0, min(view.page + self.delta, view.total_pages - 1))
            if target_page == view.page:
                return

            ctx = view.sync_guild_context(interaction=interaction)
            try:
                new_board_page = await load_server_fame_board_page(
                    server_id=ctx.guild_id,
                    page=target_page,
                    page_size=view.page_size,
                    curr_time=ctx.curr_time,
                )
            except Exception as err:
                logger.exception("Failed to load fame board page %s in server %s", target_page, ctx.guild_id)
                await send_ephemeral_notice(
                    interaction=interaction,
                    message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
                )
                return

            resolved_profiles = await resolve_user_profiles(
                guild=ctx.guild,
                bot=ctx.bot,
                user_ids=[entry.user_id for entry in new_board_page.entries],
                existing=view.profiles,
            )
            view.profiles.update(resolved_profiles)
            view._render_seq += 1
            payload = await build_fame_board_payload(
                board_page=new_board_page,
                profiles=view.profiles,
                embed_color=view.embed_color,
                guild=view.guild,
                render_seq=view._render_seq,
            )
            if view.is_finished():
                return

            view.set_page_data(board_page=new_board_page)
            await interaction.edit_original_response(
                embed=payload.embed,
                attachments=[payload.file] if payload.file is not None else [],
                view=view,
            )


class FameBoardView(ViewContextMixin, discord.ui.View):
    """Caller-only paginated view loading each server fame board page on demand."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        board_page: UserFameTotalsPage,
        profiles: Mapping[str, ResolvedUserProfile] | None = None,
        timeout: float = FAME_BOARD_TIMEOUT_SECONDS,
    ) -> None:
        if board_page.page_size <= 0:
            raise ValueError("page_size must be positive")
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.board_page = board_page
        self.profiles: dict[str, ResolvedUserProfile] = dict(profiles) if profiles is not None else {}
        self.page_size = board_page.page_size
        self.total_pages = board_page.total_pages
        self.page = board_page.page
        self.message: discord.Message | None = None
        self._render_seq: int = 0
        self._page_lock = asyncio.Lock()

        self.prev_button = _PaginationButton(label="◀ Previous", delta=-1)
        self.next_button = _PaginationButton(label="Next ▶", delta=1)
        self.add_item(self.prev_button)
        self.add_item(self.next_button)
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.prev_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= self.total_pages - 1

    def set_page_data(self, *, board_page: UserFameTotalsPage) -> None:
        self.board_page = board_page
        self.page_size = board_page.page_size
        self.total_pages = board_page.total_pages
        self.page = board_page.page
        self._sync_buttons()

    async def build_current_payload(self) -> FameBoardPayload:
        """Builds the current page's Discord embed and optional rendered PNG attachment."""
        return await build_fame_board_payload(
            board_page=self.board_page,
            profiles=self.profiles,
            embed_color=self.embed_color,
            guild=self.guild,
            render_seq=self._render_seq,
        )

    def disable_all(self) -> None:
        self.prev_button.disabled = True
        self.next_button.disabled = True

    async def on_timeout(self) -> None:
        async with self._page_lock:
            self.disable_all()
            if self.message is None:
                return
            try:
                await self.message.edit(view=self)
            except (discord.NotFound, discord.HTTPException):
                logger.debug("Could not edit timed-out fame board message %s", getattr(self.message, "id", None))
