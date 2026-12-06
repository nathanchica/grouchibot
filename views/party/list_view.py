import logging
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from typing import Final

import discord

from db.constants import PartyCategory
from db.parties.types import PartyListPage
from services.party.queries import load_server_parties_page
from services.party.types import CreatePartyResult
from utils.constants import GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    ViewContext,
    ViewContextMixin,
    authorize_caller_interaction,
    sanitize_db_error_message,
)
from views.party.delete_view import edit_view_from_interaction
from views.party.formatting import (
    CATEGORY_DISPLAY_NAMES,
    PARTY_VIEW_TIMEOUT_SECONDS,
    format_party_list_body,
    format_party_pagination_footer,
    format_party_role_warnings,
)
from views.party.info_view import PartyInfoView
from views.party.modals import CreatePartyModal

logger = logging.getLogger(__name__)

PARTY_LIST_MEMBER_FILTER_VALUE: Final[str] = "member"
PARTY_LIST_LEADER_FILTER_VALUE: Final[str] = "leader"


def _build_party_list_filter_options(
    *,
    filter_member: bool = False,
    filter_leader: bool = False,
    selected_categories: AbstractSet[PartyCategory] = frozenset(),
) -> list[discord.SelectOption]:
    options = [
        discord.SelectOption(
            label="Member",
            value=PARTY_LIST_MEMBER_FILTER_VALUE,
            default=filter_member,
        ),
        discord.SelectOption(
            label="Leading",
            value=PARTY_LIST_LEADER_FILTER_VALUE,
            default=filter_leader,
        ),
    ]
    options.extend(
        discord.SelectOption(
            label=label,
            value=category.value,
            default=(category in selected_categories),
        )
        for category, label in CATEGORY_DISPLAY_NAMES.items()
    )
    return options


class _PartyListFilterSelect(discord.ui.Select["PartyListView"]):
    def __init__(self) -> None:
        options = _build_party_list_filter_options()
        super().__init__(
            placeholder="Filter by membership, leadership, or category...",
            min_values=0,
            max_values=len(options),
            required=False,
            options=options,
        )

    def sync_selected(
        self,
        *,
        filter_member: bool,
        filter_leader: bool,
        selected_categories: Sequence[PartyCategory],
    ) -> None:
        selected_category_values = {category.value for category in selected_categories}
        for option in self.options:
            if option.value == PARTY_LIST_MEMBER_FILTER_VALUE:
                option.default = filter_member
            elif option.value == PARTY_LIST_LEADER_FILTER_VALUE:
                option.default = filter_leader
            else:
                option.default = option.value in selected_category_values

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

        selected_set = set(self.values)
        filter_member = PARTY_LIST_MEMBER_FILTER_VALUE in selected_set
        filter_leader = PARTY_LIST_LEADER_FILTER_VALUE in selected_set
        selected_categories = tuple(category for category in PartyCategory if category.value in selected_set)

        ctx = view.sync_guild_context(interaction=interaction)

        await interaction.response.defer()
        try:
            data = await load_server_parties_page(
                ctx=ctx,
                page=0,
                page_size=view.page_size,
                categories=selected_categories or None,
                member_user_id=view.author_id if filter_member else None,
                leader_user_id=view.author_id if filter_leader else None,
            )
        except Exception as err:
            logger.exception("Failed to filter party list in server %s", ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        view.set_filtered_page_data(
            list_page=data.page,
            filter_member=filter_member,
            filter_leader=filter_leader,
            selected_categories=selected_categories,
        )
        await interaction.edit_original_response(view=view)


class _PartyListCreateButton(discord.ui.Button["PartyListView"]):
    def __init__(self) -> None:
        super().__init__(label="Create", style=discord.ButtonStyle.primary)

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

        modal = CreatePartyModal(
            db=view.db,
            author_id=view.author_id,
            on_success=view.handle_create_submitted,
        )
        await interaction.response.send_modal(modal)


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

        ctx = view.sync_guild_context(interaction=interaction)

        await interaction.response.defer()
        try:
            data = await load_server_parties_page(
                ctx=ctx,
                page=target_page,
                page_size=view.page_size,
                categories=view.selected_categories or None,
                member_user_id=view.author_id if view.filter_member else None,
                leader_user_id=view.author_id if view.filter_leader else None,
            )
        except Exception as err:
            logger.exception("Failed to load party list page %s in server %s", target_page, ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        view.set_page_data(list_page=data.page)
        await interaction.edit_original_response(view=view)


class PartyListView(ViewContextMixin, discord.ui.LayoutView):
    """Caller-only paginated LayoutView displaying server parties sorted alphabetically by alias."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        list_page: PartyListPage,
        timeout: float = PARTY_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        if list_page.page_size <= 0:
            raise ValueError("page_size must be positive")
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.list_page = list_page
        self.page_size = list_page.page_size
        self.total_pages = list_page.total_pages
        self.page = list_page.page
        self.filter_member: bool = False
        self.filter_leader: bool = False
        self.selected_categories: tuple[PartyCategory, ...] = ()
        self.message: discord.Message | None = None
        self._disabled = False

        self.filter_select = _PartyListFilterSelect()
        self.prev_button = _PartyListPaginationButton(label="◀ Previous", delta=-1)
        self.create_button = _PartyListCreateButton()
        self.next_button = _PartyListPaginationButton(label="Next ▶", delta=1)
        self.container: discord.ui.Container
        self._sync_buttons()
        self.render_list_layout()

    @property
    def has_active_filters(self) -> bool:
        return self.filter_member or self.filter_leader or bool(self.selected_categories)

    def _sync_buttons(self) -> None:
        self.filter_select.disabled = self._disabled
        self.create_button.disabled = self._disabled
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

    def set_filtered_page_data(
        self,
        *,
        list_page: PartyListPage,
        filter_member: bool,
        filter_leader: bool = False,
        selected_categories: Sequence[PartyCategory],
    ) -> None:
        self.filter_member = filter_member
        self.filter_leader = filter_leader
        self.selected_categories = tuple(selected_categories)
        self.filter_select.sync_selected(
            filter_member=self.filter_member,
            filter_leader=self.filter_leader,
            selected_categories=self.selected_categories,
        )
        self.set_page_data(list_page=list_page)

    def render_list_layout(self) -> None:
        items: list[discord.ui.Item] = [
            discord.ui.TextDisplay("## Party List"),
            discord.ui.ActionRow(self.filter_select),
            discord.ui.TextDisplay(
                format_party_list_body(
                    list_page=self.list_page,
                    has_active_filters=self.has_active_filters,
                )
            ),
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
        bottom_row = (
            discord.ui.ActionRow(self.prev_button, self.create_button, self.next_button)
            if self.total_pages > 1
            else discord.ui.ActionRow(self.create_button)
        )
        items.extend(
            [
                discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
                bottom_row,
            ]
        )

        self.container = discord.ui.Container(
            *items,
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    async def handle_create_submitted(
        self,
        interaction: discord.Interaction,
        result: CreatePartyResult,
    ) -> None:
        self.view_ctx = self.view_ctx.with_interaction(interaction=interaction)
        info_view = await PartyInfoView.from_party(
            view_ctx=self.view_ctx,
            party=result.party,
            fallback_user=interaction.user,
        )
        info_view.message = interaction.message or self.message
        try:
            await edit_view_from_interaction(interaction=interaction, view=info_view)
        except Exception:
            info_view.stop()
            raise
        self.disable_all()
        self.stop()
        warning_text = format_party_role_warnings(warnings=result.role_warnings)
        if warning_text is not None:
            await send_ephemeral_notice(interaction=interaction, message=warning_text)

    def disable_all(self) -> None:
        self._disabled = True
        self._sync_buttons()

    async def on_timeout(self) -> None:
        self.disable_all()
        self.render_list_layout()
        if self.message is None:
            return
        try:
            await self.message.edit(view=self, allowed_mentions=discord.AllowedMentions.none())
        except (discord.NotFound, discord.HTTPException):
            logger.debug("Could not edit timed-out party list message %s", getattr(self.message, "id", None))
