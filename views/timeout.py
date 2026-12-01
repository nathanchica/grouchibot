import logging
import math
from collections.abc import Sequence
from typing import Final

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from db import UserTimeout
from utils.timeouts import format_discord_timestamp
from views.common import authorize_component_interaction

logger = logging.getLogger(__name__)

TIMEOUT_LIST_PAGE_SIZE: Final[int] = 10
TIMEOUT_LIST_TIMEOUT_SECONDS: Final[int] = 300


def build_timeout_list_embed(
    *,
    timeouts: Sequence[UserTimeout],
    embed_color: int,
    page: int = 0,
    page_size: int = TIMEOUT_LIST_PAGE_SIZE,
) -> discord.Embed:
    """Builds a vertical Embed displaying a single page of active server timeouts."""
    if page_size <= 0:
        raise ValueError("page_size must be positive")

    if not timeouts:
        return discord.Embed(
            title="Active Timeouts",
            description="No users are currently timed out.",
            color=embed_color,
        )

    total_count = len(timeouts)
    total_pages = math.ceil(total_count / page_size)
    clamped_page = max(0, min(page, total_pages - 1))
    start = clamped_page * page_size
    end = start + page_size

    lines = [
        f"> **{index}.** <@{timeout.user_id}> — until {format_discord_timestamp(timestamp=timeout.expires_at)}"
        for index, timeout in enumerate(timeouts[start:end], start=start + 1)
    ]

    embed = discord.Embed(
        title="Active Timeouts",
        description="\n".join(lines),
        color=embed_color,
    )
    noun = "timeout" if total_count == 1 else "timeouts"
    if total_pages > 1:
        embed.set_footer(text=f"Page {clamped_page + 1} of {total_pages} • {total_count} active {noun}")
    else:
        embed.set_footer(text=f"{total_count} active {noun}")
    return embed


class _PaginationButton(discord.ui.Button["TimeoutListView"]):
    def __init__(self, *, label: str, delta: int) -> None:
        super().__init__(label=label, style=discord.ButtonStyle.secondary)
        self.delta = delta

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return

        if (
            await authorize_component_interaction(
                interaction=interaction,
                author_id=view.author_id,
                db=view.db,
            )
            is None
        ):
            return

        new_page = max(0, min(view.page + self.delta, view.total_pages - 1))
        if new_page == view.page:
            await interaction.response.defer()
            return

        view.set_page(page=new_page)
        await interaction.response.edit_message(embed=view.build_current_embed(), view=view)


class TimeoutListView(discord.ui.View):
    """Caller-only paginated view for browsing active timeouts when more than one page exists."""

    def __init__(
        self,
        *,
        db: AsyncIOMotorDatabase,
        author_id: int,
        timeouts: Sequence[UserTimeout],
        embed_color: int,
        page_size: int = TIMEOUT_LIST_PAGE_SIZE,
        timeout: float = TIMEOUT_LIST_TIMEOUT_SECONDS,
    ) -> None:
        if page_size <= 0:
            raise ValueError("page_size must be positive")
        super().__init__(timeout=timeout)
        self.db = db
        self.author_id = author_id
        self.timeouts = tuple(timeouts)
        self.embed_color = embed_color
        self.page_size = page_size
        self.total_pages = max(1, math.ceil(len(self.timeouts) / page_size))
        self.page = 0
        self.message: discord.Message | None = None

        self.prev_button = _PaginationButton(label="◀ Previous", delta=-1)
        self.next_button = _PaginationButton(label="Next ▶", delta=1)
        self.add_item(self.prev_button)
        self.add_item(self.next_button)
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.prev_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= self.total_pages - 1

    def set_page(self, *, page: int) -> None:
        self.page = max(0, min(page, self.total_pages - 1))
        self._sync_buttons()

    def build_current_embed(self) -> discord.Embed:
        return build_timeout_list_embed(
            timeouts=self.timeouts,
            embed_color=self.embed_color,
            page=self.page,
            page_size=self.page_size,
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
            logger.debug("Could not edit timed-out timeout list message %s", getattr(self.message, "id", None))
