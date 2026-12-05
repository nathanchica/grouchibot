import logging
import math
from collections.abc import Mapping
from typing import Final, Self

import discord
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.models import Party
from db.parties import PartyMembersPage
from services.party.actions import (
    DeletePartyResult,
    EditPartyResult,
    JoinPartyResult,
    UpdatePartySelfResult,
    get_party_self_info,
    leave_server_party,
    load_party_members_page,
    prepare_party_delete,
    prepare_party_edit,
    prepare_party_join,
)
from services.party.errors import PartyNotFoundError, PartyServiceError
from utils.constants import GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from utils.user import resolve_display_names
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    authorize_caller_interaction,
    authorize_guild_user_interaction,
    sanitize_db_error_message,
)
from views.party.delete_view import PartyDeleteConfirmView, edit_view_from_interaction
from views.party.formatting import (
    PARTY_EMBED_COLOR,
    PARTY_NO_LONGER_EXISTS_ERROR,
    PARTY_PAGE_SIZE,
    PARTY_VIEW_TIMEOUT_SECONDS,
    PRIVATE_EMPTY_PARTY_NOTICE,
    format_party_deleted_message,
    format_party_error_message,
    format_party_info_header,
    format_party_info_roster,
    format_party_pagination_footer,
)
from views.party.modals import EditPartyModal, JoinPartyModal, PartySelfModal

logger = logging.getLogger(__name__)

_MAX_LAYOUT_VIEW_CONTENT_LENGTH: Final[int] = 4000


def build_initial_party_members_page(
    *,
    party: Party,
    page: int = 0,
    page_size: int = PARTY_PAGE_SIZE,
) -> PartyMembersPage:
    """Builds a clamped `PartyMembersPage` slice directly from an in-memory `Party` model."""
    if page_size <= 0:
        raise ValueError("page_size must be positive")
    total_count = len(party.members)
    if total_count <= 0:
        return PartyMembersPage(
            party_id=party.id,
            server_id=party.server_id,
            name=party.name,
            alias=party.alias,
            category=party.category,
            access=party.access,
            description=party.description,
            host_id=party.host_id,
            members=(),
            page=0,
            page_size=page_size,
            total_count=0,
            total_pages=1,
        )

    total_pages = math.ceil(total_count / page_size)
    clamped_page = max(0, min(page, total_pages - 1))
    start = clamped_page * page_size
    return PartyMembersPage(
        party_id=party.id,
        server_id=party.server_id,
        name=party.name,
        alias=party.alias,
        category=party.category,
        access=party.access,
        description=party.description,
        host_id=party.host_id,
        members=tuple(party.members[start : start + page_size]),
        page=clamped_page,
        page_size=page_size,
        total_count=total_count,
        total_pages=total_pages,
    )


class _PartyJoinButton(discord.ui.Button["PartyInfoView"]):
    def __init__(self) -> None:
        super().__init__(label="Join", style=discord.ButtonStyle.success)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        if not await authorize_guild_user_interaction(interaction=interaction, db=view.db):
            return

        try:
            ctx = await prepare_party_join(
                db=view.db,
                guild_id=interaction.guild.id,
                actor=interaction.user,
                party_id=view.party_id,
            )
        except PartyNotFoundError:
            await view.handle_party_missing(interaction)
            return
        except PartyServiceError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_party_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to prepare party join on card %s", view.party_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        modal = JoinPartyModal(
            db=view.db,
            party_id=view.party_id,
            party_alias=ctx.party.alias,
            on_success=view.handle_modal_mutation_refresh,
            on_party_deleted=view.handle_party_missing,
        )
        await interaction.response.send_modal(modal)


class _PartyLeaveButton(discord.ui.Button["PartyInfoView"]):
    def __init__(self) -> None:
        super().__init__(label="Leave", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        if not await authorize_guild_user_interaction(interaction=interaction, db=view.db):
            return

        try:
            result = await leave_server_party(
                db=view.db,
                guild_id=interaction.guild.id,
                actor_id=interaction.user.id,
                party_id=view.party_id,
            )
        except PartyNotFoundError:
            await view.handle_party_missing(interaction)
            return
        except PartyServiceError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_party_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to leave party on card %s", view.party_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        refreshed = await view.refresh_from_interaction(interaction=interaction)
        if refreshed and result.became_empty and result.is_private:
            await send_ephemeral_notice(
                interaction=interaction,
                message=PRIVATE_EMPTY_PARTY_NOTICE,
            )


class _PartyMyInfoButton(discord.ui.Button["PartyInfoView"]):
    def __init__(self) -> None:
        super().__init__(label="My Info", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        if not await authorize_guild_user_interaction(interaction=interaction, db=view.db):
            return

        try:
            self_info = await get_party_self_info(
                db=view.db,
                guild_id=interaction.guild.id,
                actor_id=interaction.user.id,
                party_id=view.party_id,
            )
        except PartyNotFoundError:
            await view.handle_party_missing(interaction)
            return
        except PartyServiceError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_party_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to load self info on card %s", view.party_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        modal = PartySelfModal(
            db=view.db,
            party_id=view.party_id,
            party_alias=self_info.party.alias,
            member=self_info.member,
            on_success=view.handle_modal_mutation_refresh,
            on_party_deleted=view.handle_party_missing,
        )
        await interaction.response.send_modal(modal)


class _PartyEditButton(discord.ui.Button["PartyInfoView"]):
    def __init__(self) -> None:
        super().__init__(label="Edit", style=discord.ButtonStyle.primary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        if not await authorize_guild_user_interaction(interaction=interaction, db=view.db):
            return

        try:
            edit_ctx = await prepare_party_edit(
                db=view.db,
                guild_id=interaction.guild.id,
                actor=interaction.user,
                party_id=view.party_id,
            )
        except PartyNotFoundError:
            await view.handle_party_missing(interaction)
            return
        except PartyServiceError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_party_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to prepare party edit on card %s", view.party_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        modal = EditPartyModal(
            db=view.db,
            party=edit_ctx.party,
            on_success=view.handle_modal_mutation_refresh,
            on_party_deleted=view.handle_party_missing,
        )
        await interaction.response.send_modal(modal)


class _PartyDeleteButton(discord.ui.Button["PartyInfoView"]):
    def __init__(self) -> None:
        super().__init__(label="Delete", style=discord.ButtonStyle.danger)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        if not await authorize_guild_user_interaction(interaction=interaction, db=view.db):
            return

        try:
            delete_ctx = await prepare_party_delete(
                db=view.db,
                guild_id=interaction.guild.id,
                actor=interaction.user,
                party_id=view.party_id,
            )
        except PartyNotFoundError:
            await view.handle_party_missing(interaction)
            return
        except PartyServiceError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_party_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to prepare party delete on card %s", view.party_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        confirm_view = PartyDeleteConfirmView(
            db=view.db,
            author_id=interaction.user.id,
            party=delete_ctx.party,
            embed_color=view.embed_color,
            is_ephemeral=True,
            interaction=interaction,
            on_confirmed=view.handle_party_deleted,
            on_party_missing=view.handle_party_missing_silent,
        )
        await interaction.response.send_message(view=confirm_view, ephemeral=True)


class _PartyMembersPaginationButton(discord.ui.Button["PartyInfoView"]):
    def __init__(self, *, label: str, delta: int) -> None:
        super().__init__(label=label, style=discord.ButtonStyle.secondary)
        self.delta = delta

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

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

        await interaction.response.defer()
        await view.refresh_from_interaction(
            interaction=interaction,
            target_page=target_page,
        )


class PartyInfoView(discord.ui.LayoutView):
    """Live-refreshing party card keyed by `party._id` with quick actions and 25-member pagination."""

    def __init__(
        self,
        *,
        db: AsyncIOMotorDatabase,
        author_id: int,
        members_page: PartyMembersPage,
        display_names: Mapping[str, str] | None = None,
        embed_color: int = PARTY_EMBED_COLOR,
        guild: discord.Guild | None = None,
        bot: discord.Client | None = None,
        timeout: float = PARTY_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        if members_page.party_id is None:
            raise ValueError("members_page.party_id is required for PartyInfoView")
        if members_page.page_size <= 0:
            raise ValueError("page_size must be positive")
        super().__init__(timeout=timeout)
        self.db = db
        self.author_id = author_id
        self.party_id: ObjectId = members_page.party_id
        self.members_page = members_page
        self.display_names: dict[str, str] = dict(display_names) if display_names is not None else {}
        self.embed_color = embed_color
        self.guild = guild
        self.bot = bot
        self.page_size = members_page.page_size
        self.total_pages = members_page.total_pages
        self.page = members_page.page
        self.message: discord.Message | None = None
        self._disabled = False
        self._deleted = False

        self.join_button = _PartyJoinButton()
        self.leave_button = _PartyLeaveButton()
        self.self_button = _PartyMyInfoButton()
        self.edit_button = _PartyEditButton()
        self.delete_button = _PartyDeleteButton()
        self.prev_button = _PartyMembersPaginationButton(label="◀ Previous", delta=-1)
        self.next_button = _PartyMembersPaginationButton(label="Next ▶", delta=1)

        self.container: discord.ui.Container
        self._sync_buttons()
        self.render_info_layout()

    @classmethod
    async def from_party(
        cls,
        *,
        db: AsyncIOMotorDatabase,
        author_id: int,
        party: Party,
        embed_color: int = PARTY_EMBED_COLOR,
        guild: discord.Guild | None = None,
        bot: discord.Client | None = None,
        fallback_user: discord.abc.User | None = None,
        timeout: float = PARTY_VIEW_TIMEOUT_SECONDS,
    ) -> Self:
        """Constructs a `PartyInfoView` directly from a freshly created `Party` model."""
        members_page = build_initial_party_members_page(party=party)
        seed_names: dict[str, str] = {}
        raw_display = getattr(fallback_user, "display_name", None) if fallback_user is not None else None
        if fallback_user is not None and isinstance(raw_display, str) and raw_display.strip():
            seed_names[str(fallback_user.id)] = raw_display.strip()

        target_ids = [member.user_id for member in members_page.members]
        if members_page.host_id is not None:
            target_ids.append(members_page.host_id)
        resolved = await resolve_display_names(
            guild=guild,
            bot=bot,
            user_ids=target_ids,
            existing=seed_names,
        )
        return cls(
            db=db,
            author_id=author_id,
            members_page=members_page,
            display_names=resolved,
            embed_color=embed_color,
            guild=guild,
            bot=bot,
            timeout=timeout,
        )

    def _capture_message(self, *, interaction: discord.Interaction) -> None:
        if self.message is None and interaction.message is not None:
            self.message = interaction.message

    def _sync_buttons(self) -> None:
        action_buttons = (
            self.join_button,
            self.leave_button,
            self.self_button,
            self.edit_button,
            self.delete_button,
        )
        for button in action_buttons:
            button.disabled = self._disabled or self._deleted

        if self._disabled or self._deleted:
            self.prev_button.disabled = True
            self.next_button.disabled = True
            return
        self.prev_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= self.total_pages - 1

    def set_page_data(self, *, members_page: PartyMembersPage) -> None:
        self.members_page = members_page
        self.page_size = members_page.page_size
        self.total_pages = members_page.total_pages
        self.page = members_page.page
        self._sync_buttons()
        self.render_info_layout()

    def render_info_layout(self, *, note: str | None = None) -> None:
        roster_text = format_party_info_roster(
            page=self.members_page,
            display_names=self.display_names,
        )
        footer_text = format_party_pagination_footer(
            page=self.page,
            total_pages=self.total_pages,
            total_count=self.members_page.total_count,
            singular="member",
            plural="members",
        )
        header_text = format_party_info_header(
            page=self.members_page,
            display_names=self.display_names,
            note=note,
        )
        if (
            note is not None
            and len(header_text) + len(roster_text) + len(footer_text) >= _MAX_LAYOUT_VIEW_CONTENT_LENGTH
        ):
            header_text = format_party_info_header(
                page=self.members_page,
                display_names=self.display_names,
                note=None,
            )

        items: list[discord.ui.Item] = [
            discord.ui.TextDisplay(header_text),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay(roster_text),
            discord.ui.TextDisplay(footer_text),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(
                self.join_button,
                self.leave_button,
                self.self_button,
                self.edit_button,
                self.delete_button,
            ),
        ]
        if self.total_pages > 1:
            items.append(discord.ui.ActionRow(self.prev_button, self.next_button))

        self.container = discord.ui.Container(
            *items,
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def render_deleted_layout(self, *, body: str | None = None) -> None:
        self._deleted = True
        self._disabled = True
        self._sync_buttons()
        resolved_body = body or f"Party `{self.members_page.alias}` was deleted."
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(f"## Party Deleted\n{resolved_body}"),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(
                self.join_button,
                self.leave_button,
                self.self_button,
                self.edit_button,
                self.delete_button,
            ),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    async def refresh_from_interaction(
        self,
        *,
        interaction: discord.Interaction,
        target_page: int | None = None,
        reraise_on_error: bool = False,
    ) -> bool:
        self._capture_message(interaction=interaction)
        guild = interaction.guild if interaction.guild is not None else self.guild
        if self.guild is None and guild is not None:
            self.guild = guild
        bot = self.bot if self.bot is not None else getattr(interaction, "client", None)

        requested_page = self.page if target_page is None else target_page
        try:
            data = await load_party_members_page(
                db=self.db,
                guild_id=guild.id,
                party_id=self.party_id,
                page=requested_page,
                page_size=self.page_size,
                guild=guild,
                bot=bot,
            )
        except PartyNotFoundError:
            await self.handle_party_missing(interaction)
            return False
        except Exception as err:
            if reraise_on_error:
                raise
            logger.exception("Failed to refresh party card %s in server %s", self.party_id, guild.id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return False

        self.display_names.update(data.display_names)
        self.set_page_data(members_page=data.page)
        await edit_view_from_interaction(interaction=interaction, view=self)
        return True

    async def handle_modal_mutation_refresh(
        self,
        interaction: discord.Interaction,
        _result: JoinPartyResult | EditPartyResult | UpdatePartySelfResult,
    ) -> None:
        await self.refresh_from_interaction(
            interaction=interaction,
            reraise_on_error=True,
        )

    async def handle_party_missing(self, interaction: discord.Interaction) -> None:
        self._capture_message(interaction=interaction)
        self.stop()
        self.render_deleted_layout()
        await send_ephemeral_notice(
            interaction=interaction,
            message=PARTY_NO_LONGER_EXISTS_ERROR,
        )
        await self._safe_edit_view()

    async def handle_party_missing_silent(self, _interaction: discord.Interaction) -> None:
        self.stop()
        self.render_deleted_layout()
        await self._safe_edit_view()

    async def handle_party_deleted(
        self,
        _interaction: discord.Interaction,
        result: DeletePartyResult,
    ) -> None:
        self.stop()
        self.render_deleted_layout(body=format_party_deleted_message(party=result.party))
        await self._safe_edit_view()

    async def _safe_edit_view(self) -> None:
        if self.message is None:
            return
        try:
            await self.message.edit(view=self)
        except (discord.NotFound, discord.HTTPException):
            logger.debug("Could not edit party info message %s", getattr(self.message, "id", None))

    def disable_all(self) -> None:
        self._disabled = True
        self._sync_buttons()

    async def on_timeout(self) -> None:
        self.disable_all()
        if not self._deleted:
            self.render_info_layout()
        await self._safe_edit_view()
