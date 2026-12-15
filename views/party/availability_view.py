import logging
import math

import discord

from services.availability.types import require_positive_int
from services.party.types import PARTY_AVAILABILITY_PAGE_SIZE, PartyAvailabilityResult
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    ViewContext,
    ViewContextMixin,
    authorize_caller_interaction,
    edit_view_from_interaction,
    safe_edit_layout_view,
)
from views.party.formatting import (
    PARTY_VIEW_TIMEOUT_SECONDS,
    format_party_availability_body,
    format_party_availability_header,
    format_party_pagination_footer,
)

logger = logging.getLogger(__name__)


class _PartyAvailabilityPaginationButton(discord.ui.Button["PartyAvailabilityView"]):
    def __init__(self, *, label: str, delta: int) -> None:
        super().__init__(label=label, style=discord.ButtonStyle.secondary)
        self.delta = delta

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        if not view.is_ephemeral and view.message is None and interaction.message is not None:
            view.message = interaction.message

        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        target_page = max(0, min(view.page + self.delta, view.total_pages - 1))
        if target_page == view.page:
            await interaction.response.defer()
            return

        view.set_page(page=target_page)
        await edit_view_from_interaction(interaction=interaction, view=view)


class PartyAvailabilityView(ViewContextMixin, discord.ui.LayoutView):
    """Caller-only paginated LayoutView displaying party members available at a queried time."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        result: PartyAvailabilityResult,
        page_size: int = PARTY_AVAILABILITY_PAGE_SIZE,
        entity_label: str = "party",
        is_ephemeral: bool = False,
        interaction: discord.Interaction | None = None,
        timeout: float = PARTY_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        size = require_positive_int(value=page_size, name="page_size")
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.result = result
        self.page_size = size
        self.entity_label = entity_label
        self.is_ephemeral = is_ephemeral
        self.interaction = interaction
        self.total_pages = max(1, math.ceil(result.total_count / size))
        self.page = 0
        self.message: discord.Message | None = None
        self._disabled = False

        self.prev_button = _PartyAvailabilityPaginationButton(label="◀ Previous", delta=-1)
        self.next_button = _PartyAvailabilityPaginationButton(label="Next ▶", delta=1)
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

    def set_page(self, *, page: int) -> None:
        """Updates the active zero-based page index, syncs pagination buttons, and re-renders."""
        self.page = max(0, min(page, self.total_pages - 1))
        self._sync_buttons()
        self.render_layout()

    def render_layout(self) -> None:
        """Rebuilds the Components V2 container for the active page."""
        items: list[discord.ui.Item] = [
            discord.ui.TextDisplay(format_party_availability_header(result=self.result)),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay(
                format_party_availability_body(
                    result=self.result,
                    page=self.page,
                    page_size=self.page_size,
                    entity_label=self.entity_label,
                )
            ),
        ]
        if self.result.total_count > 0:
            items.append(
                discord.ui.TextDisplay(
                    format_party_pagination_footer(
                        page=self.page,
                        total_pages=self.total_pages,
                        total_count=self.result.total_count,
                        singular="available member",
                        plural="available members",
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
        """Disables all interactive pagination controls."""
        self._disabled = True
        self._sync_buttons()

    async def on_timeout(self) -> None:
        """Disables pagination controls on the published message when the view times out."""
        self.disable_all()
        self.render_layout()
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label=f"{self.entity_label} availability",
        )
