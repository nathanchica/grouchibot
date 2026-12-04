import logging

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.parties import PartyListPage
from services.party.actions import load_server_parties_page
from utils.constants import GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    authorize_caller_interaction,
    sanitize_db_error_message,
)
from views.party.formatting import (
    PARTY_EMBED_COLOR,
    PARTY_VIEW_TIMEOUT_SECONDS,
    format_party_list_body,
    format_party_pagination_footer,
)

logger = logging.getLogger(__name__)


class _PartyListPaginationButton(discord.ui.Button["PartyListView"]):
    def __init__(self, *, label: str, delta: int) -> None:
        super().__init__(label=label, style=discord.ButtonStyle.secondary)
        self.delta = delta

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        if view.message is None and interaction.message is not None:
            view.message = interaction.message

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

        guild = interaction.guild if interaction.guild is not None else view.guild
        if view.guild is None and guild is not None:
            view.guild = guild

        await interaction.response.defer()
        try:
            data = await load_server_parties_page(
                db=view.db,
                guild_id=guild.id,
                page=target_page,
                page_size=view.page_size,
            )
        except Exception as err:
            logger.exception("Failed to load party list page %s in server %s", target_page, guild.id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        view.set_page_data(list_page=data.page)
        await interaction.edit_original_response(view=view)


class PartyListView(discord.ui.LayoutView):
    """Caller-only paginated LayoutView displaying server parties sorted alphabetically by alias."""

    def __init__(
        self,
        *,
        db: AsyncIOMotorDatabase,
        author_id: int,
        list_page: PartyListPage,
        embed_color: int = PARTY_EMBED_COLOR,
        guild: discord.Guild | None = None,
        timeout: float = PARTY_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        if list_page.page_size <= 0:
            raise ValueError("page_size must be positive")
        super().__init__(timeout=timeout)
        self.db = db
        self.author_id = author_id
        self.list_page = list_page
        self.embed_color = embed_color
        self.guild = guild
        self.page_size = list_page.page_size
        self.total_pages = list_page.total_pages
        self.page = list_page.page
        self.message: discord.Message | None = None
        self._disabled = False

        self.prev_button = _PartyListPaginationButton(label="◀ Previous", delta=-1)
        self.next_button = _PartyListPaginationButton(label="Next ▶", delta=1)
        self.container: discord.ui.Container
        self._sync_buttons()
        self.render_list_layout()

    def _sync_buttons(self) -> None:
        if self._disabled:
            self.prev_button.disabled = True
            self.next_button.disabled = True
            return
        self.prev_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= self.total_pages - 1

    def set_page_data(self, *, list_page: PartyListPage) -> None:
        self.list_page = list_page
        self.page_size = list_page.page_size
        self.total_pages = list_page.total_pages
        self.page = list_page.page
        self._sync_buttons()
        self.render_list_layout()

    def render_list_layout(self) -> None:
        items: list[discord.ui.Item] = [
            discord.ui.TextDisplay("## Server Parties"),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay(format_party_list_body(list_page=self.list_page)),
        ]
        if self.list_page.total_count > 0:
            items.append(
                discord.ui.TextDisplay(
                    format_party_pagination_footer(
                        page=self.page,
                        total_pages=self.total_pages,
                        total_count=self.list_page.total_count,
                        singular="party",
                        plural="parties",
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
        self._disabled = True
        self._sync_buttons()

    async def on_timeout(self) -> None:
        self.disable_all()
        self.render_list_layout()
        if self.message is None:
            return
        try:
            await self.message.edit(view=self)
        except (discord.NotFound, discord.HTTPException):
            logger.debug("Could not edit timed-out party list message %s", getattr(self.message, "id", None))
