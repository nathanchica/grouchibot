import logging

import discord
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase

from services.party.actions import (
    PartySelfInfoResult,
    UpdatePartySelfResult,
    get_party_self_info,
)
from services.party.errors import PartyError, PartyErrorCode
from utils.constants import GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    authorize_caller_interaction,
    sanitize_db_error_message,
)
from views.party.delete_view import edit_view_from_interaction, safe_edit_layout_view
from views.party.formatting import (
    PARTY_EMBED_COLOR,
    PARTY_NO_LONGER_EXISTS_ERROR,
    PARTY_VIEW_TIMEOUT_SECONDS,
    format_party_error_message,
    format_party_self_details,
    format_party_self_header,
    format_party_self_passport_header,
    format_party_self_updated_note,
)
from views.party.modals import PartySelfModal

logger = logging.getLogger(__name__)


def _extract_user_display_name(*, user: object | None) -> str | None:
    raw_name = getattr(user, "display_name", None) if user is not None else None
    if isinstance(raw_name, str) and raw_name.strip():
        return raw_name.strip()
    return None


def _extract_user_avatar_url(*, user: object | None) -> str | None:
    asset = getattr(user, "display_avatar", None) if user is not None else None
    raw_url = getattr(asset, "url", None) if asset is not None else None
    if isinstance(raw_url, str) and raw_url.strip():
        return raw_url.strip()
    return None


class _EditSelfButton(discord.ui.Button["PartySelfView"]):
    def __init__(self) -> None:
        super().__init__(label="Edit My Info", style=discord.ButtonStyle.primary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        if not view.is_ephemeral and view.message is None and interaction.message is not None:
            view.message = interaction.message

        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            db=view.db,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        try:
            fresh_info = await get_party_self_info(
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
            if err.code is PartyErrorCode.NOT_MEMBER:
                await view._terminate_with_notice(
                    interaction=interaction,
                    message=format_party_error_message(error=err),
                )
                return
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_party_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to load party self info for party %s", view.party_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        view._capture_user_identity(user=interaction.user)
        view.self_info = fresh_info
        modal = PartySelfModal(
            db=view.db,
            party_id=view.party_id,
            party_alias=fresh_info.party.alias,
            member=fresh_info.member,
            author_id=view.author_id,
            on_success=view.handle_modal_submitted,
            on_party_deleted=view.handle_party_missing,
        )
        await interaction.response.send_modal(modal)


class PartySelfView(discord.ui.LayoutView):
    """Caller-only membership card showing a user passport with bio/type/expiry and an Edit My Info button."""

    def __init__(
        self,
        *,
        db: AsyncIOMotorDatabase,
        author_id: int,
        self_info: PartySelfInfoResult,
        user: discord.abc.User | None = None,
        embed_color: int = PARTY_EMBED_COLOR,
        is_ephemeral: bool = False,
        interaction: discord.Interaction | None = None,
        timeout: float = PARTY_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        if self_info.party.id is None:
            raise ValueError("party._id is required for PartySelfView")
        super().__init__(timeout=timeout)
        self.db = db
        self.author_id = author_id
        self.self_info = self_info
        self.party_id: ObjectId = self_info.party.id
        self.embed_color = embed_color
        self.is_ephemeral = is_ephemeral
        self.interaction: discord.Interaction | None = interaction
        self.message: discord.Message | None = None
        self.display_name: str | None = None
        self.avatar_url: str | None = None
        resolved_user = user if user is not None else getattr(interaction, "user", None)
        self._capture_user_identity(user=resolved_user)

        self.edit_button = _EditSelfButton()
        self.thumbnail: discord.ui.Thumbnail | None = None
        self.passport_section: discord.ui.Section | None = None
        self.container: discord.ui.Container
        self.render_self_layout()

    def _capture_user_identity(self, *, user: object | None) -> None:
        display_name = _extract_user_display_name(user=user)
        if display_name is not None:
            self.display_name = display_name
        avatar_url = _extract_user_avatar_url(user=user)
        if avatar_url is not None:
            self.avatar_url = avatar_url

    def render_self_layout(self, *, note: str | None = None) -> None:
        header_text = format_party_self_header(party=self.self_info.party, note=note)
        passport_header = format_party_self_passport_header(
            user_id=self.self_info.member.user_id,
            display_name=self.display_name,
        )
        details_text = format_party_self_details(self_info=self.self_info)
        passport_items: list[discord.ui.TextDisplay] = [
            discord.ui.TextDisplay(passport_header),
            discord.ui.TextDisplay(details_text),
        ]

        container_items: list[discord.ui.Item] = [
            discord.ui.TextDisplay(header_text),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
        ]
        if self.avatar_url is not None:
            self.thumbnail = discord.ui.Thumbnail(self.avatar_url)
            self.passport_section = discord.ui.Section(
                *passport_items,
                accessory=self.thumbnail,
            )
            container_items.append(self.passport_section)
        else:
            self.thumbnail = None
            self.passport_section = None
            container_items.extend(passport_items)

        container_items.extend(
            [
                discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
                discord.ui.ActionRow(self.edit_button),
            ]
        )
        self.container = discord.ui.Container(
            *container_items,
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    async def handle_modal_submitted(
        self,
        interaction: discord.Interaction,
        result: UpdatePartySelfResult,
    ) -> None:
        self._capture_user_identity(user=interaction.user)
        self.self_info = PartySelfInfoResult(
            party=result.party,
            member=result.member,
            is_leader=(str(self.author_id) in result.party.leader_ids),
        )
        self.render_self_layout(note=format_party_self_updated_note(result=result))
        await edit_view_from_interaction(interaction=interaction, view=self)

    async def _terminate_with_notice(
        self,
        *,
        interaction: discord.Interaction,
        message: str,
    ) -> None:
        self.disable_all()
        self.stop()
        self.render_self_layout(note=message)
        await send_ephemeral_notice(interaction=interaction, message=message)
        await self._safe_edit_view()

    async def handle_party_missing(self, interaction: discord.Interaction) -> None:
        await self._terminate_with_notice(
            interaction=interaction,
            message=PARTY_NO_LONGER_EXISTS_ERROR,
        )

    async def _safe_edit_view(self) -> None:
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="party self",
        )

    def disable_all(self) -> None:
        self.edit_button.disabled = True

    async def on_timeout(self) -> None:
        self.disable_all()
        self.render_self_layout()
        await self._safe_edit_view()
