import logging
from collections.abc import Mapping
from typing import Literal, Self

import discord
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.models import Party
from db.parties.queries import build_party_info_summary
from db.parties.types import PartyInfoSummary, PartyMembersPage
from services.party.actions import (
    JoinPartyResult,
    UpdatePartySelfResult,
    get_party_self_info,
    leave_server_party,
    load_party_info_card,
    load_party_members_page,
    prepare_party_join,
)
from services.party.errors import PartyError, PartyErrorCode
from services.party.roles import PartyRoleWarningCode
from utils.constants import GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from utils.user import resolve_display_names
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    authorize_caller_interaction,
    authorize_guild_user_interaction,
    sanitize_db_error_message,
)
from views.party.delete_view import edit_view_from_interaction
from views.party.formatting import (
    PARTY_BECAME_LEADERLESS_NOTICE,
    PARTY_EMBED_COLOR,
    PARTY_MEMBERS_PAGE_SIZE,
    PARTY_NO_LONGER_EXISTS_ERROR,
    PARTY_VIEW_TIMEOUT_SECONDS,
    PRIVATE_EMPTY_PARTY_NOTICE,
    format_party_error_message,
    format_party_info_header,
    format_party_info_leaders,
    format_party_members_roster,
    format_party_pagination_footer,
    format_party_role_warnings,
)
from views.party.modals import JoinPartyModal, PartySelfModal

logger = logging.getLogger(__name__)

PartyInfoViewMode = Literal["info", "members"]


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
                guild=interaction.guild,
            )
        except PartyError as err:
            if err.code is PartyErrorCode.PARTY_NOT_FOUND:
                await view.handle_party_missing(interaction)
                return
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


class _PartyViewMembersButton(discord.ui.Button["PartyInfoView"]):
    def __init__(self) -> None:
        super().__init__(label="View members", style=discord.ButtonStyle.primary)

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

        guild, bot = view._resolve_guild_and_bot(interaction=interaction)
        await interaction.response.defer()
        try:
            data = await load_party_members_page(
                db=view.db,
                guild_id=guild.id,
                party_id=view.party_id,
                page=0,
                page_size=view.page_size,
                guild=guild,
                bot=bot,
                existing_display_names=view.display_names,
            )
        except PartyError as err:
            if err.code is PartyErrorCode.PARTY_NOT_FOUND:
                await view.handle_party_missing(interaction)
                return
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_party_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to load party members on card %s in server %s", view.party_id, guild.id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        view.display_names.update(data.display_names)
        view.set_members_page_data(members_page=data.page)
        await edit_view_from_interaction(interaction=interaction, view=view)
        warning_text = format_party_role_warnings(warnings=data.role_warnings)
        if warning_text is not None:
            await send_ephemeral_notice(interaction=interaction, message=warning_text)


class _PartyMyInfoButton(discord.ui.Button["PartyInfoView"]):
    def __init__(self) -> None:
        super().__init__(label="My info", style=discord.ButtonStyle.secondary)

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
                guild=interaction.guild,
            )
        except PartyError as err:
            if err.code is PartyErrorCode.PARTY_NOT_FOUND:
                await view.handle_party_missing(interaction)
                return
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
                guild=interaction.guild,
                actor=interaction.user if isinstance(interaction.user, discord.Member) else None,
            )
        except PartyError as err:
            if err.code is PartyErrorCode.PARTY_NOT_FOUND:
                await view.handle_party_missing(interaction)
                return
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

        refresh_warnings: list[PartyRoleWarningCode] = []
        refreshed = await view.refresh_from_interaction(
            interaction=interaction,
            warnings_out=refresh_warnings,
        )
        if refreshed:
            notices: list[str] = []
            if result.became_empty and result.is_private:
                notices.append(PRIVATE_EMPTY_PARTY_NOTICE)
            elif result.became_leaderless:
                notices.append(PARTY_BECAME_LEADERLESS_NOTICE)
            warning_text = format_party_role_warnings(warnings=(*result.role_warnings, *refresh_warnings))
            if warning_text is not None:
                notices.append(warning_text)
            if notices:
                await send_ephemeral_notice(
                    interaction=interaction,
                    message="\n".join(notices),
                )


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


class _PartyReturnToInfoButton(discord.ui.Button["PartyInfoView"]):
    def __init__(self) -> None:
        super().__init__(label="Party info", style=discord.ButtonStyle.primary)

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

        guild, bot = view._resolve_guild_and_bot(interaction=interaction)
        await interaction.response.defer()
        try:
            data = await load_party_info_card(
                db=view.db,
                guild_id=guild.id,
                party_id=view.party_id,
                guild=guild,
                bot=bot,
                existing_display_names=view.display_names,
            )
        except PartyError as err:
            if err.code is PartyErrorCode.PARTY_NOT_FOUND:
                await view.handle_party_missing(interaction)
                return
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_party_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to return to party info on card %s in server %s", view.party_id, guild.id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        view.display_names.update(data.display_names)
        view.set_summary_data(summary=data.summary)
        await edit_view_from_interaction(interaction=interaction, view=view)
        warning_text = format_party_role_warnings(warnings=data.role_warnings)
        if warning_text is not None:
            await send_ephemeral_notice(interaction=interaction, message=warning_text)


class PartyInfoView(discord.ui.LayoutView):
    """Live-refreshing party card keyed by `party._id` supporting Info and 15-member Roster modes."""

    def __init__(
        self,
        *,
        db: AsyncIOMotorDatabase,
        author_id: int,
        summary: PartyInfoSummary,
        display_names: Mapping[str, str] | None = None,
        members_page: PartyMembersPage | None = None,
        mode: PartyInfoViewMode = "info",
        page_size: int = PARTY_MEMBERS_PAGE_SIZE,
        embed_color: int = PARTY_EMBED_COLOR,
        guild: discord.Guild | None = None,
        bot: discord.Client | None = None,
        known_role_id: str | None = None,
        timeout: float = PARTY_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        if summary.party_id is None:
            raise ValueError("summary.party_id is required for PartyInfoView")
        if page_size <= 0:
            raise ValueError("page_size must be positive")
        if mode == "members" and members_page is None:
            raise ValueError("members_page is required when mode='members'")
        super().__init__(timeout=timeout)
        self.db = db
        self.author_id = author_id
        self.party_id: ObjectId = summary.party_id
        self.summary = summary
        self.members_page = members_page
        self.display_names: dict[str, str] = dict(display_names) if display_names is not None else {}
        self.mode: PartyInfoViewMode = mode
        self.embed_color = embed_color
        self.guild = guild
        self.bot = bot
        self._known_role_id = known_role_id
        self.page_size = members_page.page_size if members_page is not None else page_size
        self.total_pages = members_page.total_pages if members_page is not None else 1
        self.page = members_page.page if members_page is not None else 0
        self.message: discord.Message | None = None
        self._disabled = False
        self._deleted = False

        self.join_button = _PartyJoinButton()
        self.view_members_button = _PartyViewMembersButton()
        self.self_button = _PartyMyInfoButton()
        self.leave_button = _PartyLeaveButton()

        self.prev_button = _PartyMembersPaginationButton(label="◀ Previous", delta=-1)
        self.party_info_button = _PartyReturnToInfoButton()
        self.next_button = _PartyMembersPaginationButton(label="Next ▶", delta=1)

        self.container: discord.ui.Container
        self._sync_buttons()
        self.render_active_layout()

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
        summary = build_party_info_summary(party=party)
        seed_names: dict[str, str] = {}
        raw_display = getattr(fallback_user, "display_name", None) if fallback_user is not None else None
        if fallback_user is not None and isinstance(raw_display, str) and raw_display.strip():
            seed_names[str(fallback_user.id)] = raw_display.strip()

        resolved = await resolve_display_names(
            guild=guild,
            bot=bot,
            user_ids=summary.leader_ids,
            existing=seed_names,
        )
        return cls(
            db=db,
            author_id=author_id,
            summary=summary,
            display_names=resolved,
            embed_color=embed_color,
            guild=guild,
            bot=bot,
            known_role_id=party.role_id,
            timeout=timeout,
        )

    def _capture_message(self, *, interaction: discord.Interaction) -> None:
        if self.message is None and interaction.message is not None:
            self.message = interaction.message

    def _resolve_guild_and_bot(
        self,
        *,
        interaction: discord.Interaction,
    ) -> tuple[discord.Guild | None, discord.Client | None]:
        guild = interaction.guild if interaction.guild is not None else self.guild
        if self.guild is None and guild is not None:
            self.guild = guild
        bot = self.bot if self.bot is not None else getattr(interaction, "client", None)
        return guild, bot

    def _sync_buttons(self) -> None:
        inactive = self._disabled or self._deleted
        for button in (
            self.join_button,
            self.view_members_button,
            self.self_button,
            self.leave_button,
            self.party_info_button,
        ):
            button.disabled = inactive

        if inactive:
            self.prev_button.disabled = True
            self.next_button.disabled = True
            return
        self.prev_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= self.total_pages - 1

    def _build_active_action_row(self) -> discord.ui.ActionRow:
        if self.mode == "info":
            return discord.ui.ActionRow(
                self.join_button,
                self.view_members_button,
                self.self_button,
                self.leave_button,
            )
        if self.total_pages > 1:
            return discord.ui.ActionRow(
                self.prev_button,
                self.party_info_button,
                self.next_button,
            )
        return discord.ui.ActionRow(self.party_info_button)

    def set_summary_data(self, *, summary: PartyInfoSummary) -> None:
        self.mode = "info"
        self._known_role_id = None
        self.summary = summary
        self.members_page = None
        self.total_pages = 1
        self.page = 0
        self._sync_buttons()
        self.render_info_layout()

    def set_members_page_data(self, *, members_page: PartyMembersPage) -> None:
        self.mode = "members"
        self._known_role_id = None
        self.members_page = members_page
        self.summary = PartyInfoSummary(
            party_id=members_page.party_id,
            server_id=members_page.server_id,
            name=members_page.name,
            alias=members_page.alias,
            category=members_page.category,
            access=members_page.access,
            description=members_page.description,
            leader_ids=members_page.leader_ids,
            member_count=members_page.total_count,
            role_id=members_page.role_id,
        )
        self.page_size = members_page.page_size
        self.total_pages = members_page.total_pages
        self.page = members_page.page
        self._sync_buttons()
        self.render_members_layout()

    def render_active_layout(self) -> None:
        if self.mode == "members" and self.members_page is not None:
            self.render_members_layout()
            return
        self.render_info_layout()

    def render_info_layout(self) -> None:
        header_text = format_party_info_header(
            party=self.summary,
            guild=self.guild,
            known_role_id=self._known_role_id,
        )
        leaders_text = format_party_info_leaders(
            leader_ids=self.summary.leader_ids,
            display_names=self.display_names,
        )
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(header_text),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay(leaders_text),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            self._build_active_action_row(),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def render_members_layout(self) -> None:
        if self.members_page is None:
            raise RuntimeError("members_page is required to render members layout")
        header_text = format_party_info_header(
            party=self.members_page,
            guild=self.guild,
            known_role_id=self._known_role_id,
        )
        roster_text = format_party_members_roster(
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
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(header_text),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay(roster_text),
            discord.ui.TextDisplay(footer_text),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            self._build_active_action_row(),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def render_deleted_layout(self, *, body: str | None = None) -> None:
        self._deleted = True
        self._disabled = True
        self._sync_buttons()
        resolved_body = body or f"Party `{self.summary.alias}` was deleted."
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(f"## Party Deleted\n{resolved_body}"),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            self._build_active_action_row(),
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
        warnings_out: list[PartyRoleWarningCode] | None = None,
    ) -> bool:
        self._capture_message(interaction=interaction)
        guild, bot = self._resolve_guild_and_bot(interaction=interaction)
        loaded_warnings: tuple[PartyRoleWarningCode, ...] = ()

        try:
            if self.mode == "info" and target_page is None:
                info_data = await load_party_info_card(
                    db=self.db,
                    guild_id=guild.id,
                    party_id=self.party_id,
                    guild=guild,
                    bot=bot,
                    existing_display_names=self.display_names,
                )
                self.display_names.update(info_data.display_names)
                self.set_summary_data(summary=info_data.summary)
                loaded_warnings = info_data.role_warnings
            else:
                requested_page = self.page if target_page is None else target_page
                members_data = await load_party_members_page(
                    db=self.db,
                    guild_id=guild.id,
                    party_id=self.party_id,
                    page=requested_page,
                    page_size=self.page_size,
                    guild=guild,
                    bot=bot,
                    existing_display_names=self.display_names,
                )
                self.display_names.update(members_data.display_names)
                self.set_members_page_data(members_page=members_data.page)
                loaded_warnings = members_data.role_warnings
        except PartyError as err:
            if err.code is PartyErrorCode.PARTY_NOT_FOUND:
                await self.handle_party_missing(interaction)
                return False
            if reraise_on_error:
                raise
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_party_error_message(error=err),
            )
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

        await edit_view_from_interaction(interaction=interaction, view=self)
        if warnings_out is not None:
            warnings_out.extend(loaded_warnings)
        elif loaded_warnings:
            warning_text = format_party_role_warnings(warnings=loaded_warnings)
            if warning_text is not None:
                await send_ephemeral_notice(interaction=interaction, message=warning_text)
        return True

    async def handle_modal_mutation_refresh(
        self,
        interaction: discord.Interaction,
        result: JoinPartyResult | UpdatePartySelfResult,
    ) -> None:
        refresh_warnings: list[PartyRoleWarningCode] = []
        refreshed = await self.refresh_from_interaction(
            interaction=interaction,
            reraise_on_error=True,
            warnings_out=refresh_warnings,
        )
        if refreshed:
            warning_text = format_party_role_warnings(warnings=(*result.role_warnings, *refresh_warnings))
            if warning_text is not None:
                await send_ephemeral_notice(
                    interaction=interaction,
                    message=warning_text,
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

    async def _safe_edit_view(self) -> None:
        if self.message is None:
            return
        try:
            await self.message.edit(view=self, allowed_mentions=discord.AllowedMentions.none())
        except (discord.NotFound, discord.HTTPException):
            logger.debug("Could not edit party info message %s", getattr(self.message, "id", None))

    def disable_all(self) -> None:
        self._disabled = True
        self._sync_buttons()

    async def on_timeout(self) -> None:
        self.disable_all()
        if not self._deleted:
            self.render_active_layout()
        await self._safe_edit_view()
