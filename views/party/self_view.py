import logging

import discord
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase

from services.party.actions import (
    PartySelfInfoResult,
    UpdatePartySelfResult,
    get_party_self_info,
)
from services.party.errors import NotPartyMemberError, PartyNotFoundError, PartyServiceError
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
    format_party_self_body,
    format_party_self_updated_note,
)
from views.party.modals import PartySelfModal

logger = logging.getLogger(__name__)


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
            )
        except PartyNotFoundError:
            await view.handle_party_missing(interaction)
            return
        except NotPartyMemberError as err:
            await view._terminate_with_notice(
                interaction=interaction,
                message=format_party_error_message(error=err),
            )
            return
        except PartyServiceError as err:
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
    """Caller-only membership card showing current bio/type/expiry with an Edit My Info modal button."""

    def __init__(
        self,
        *,
        db: AsyncIOMotorDatabase,
        author_id: int,
        self_info: PartySelfInfoResult,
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

        self.edit_button = _EditSelfButton()
        self.container: discord.ui.Container
        self.render_self_layout()

    def render_self_layout(self, *, note: str | None = None) -> None:
        body = format_party_self_body(self_info=self.self_info, note=note)
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(body),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(self.edit_button),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    async def handle_modal_submitted(
        self,
        interaction: discord.Interaction,
        result: UpdatePartySelfResult,
    ) -> None:
        self.self_info = PartySelfInfoResult(
            party=result.party,
            member=result.member,
            is_host=(result.party.host_id == str(self.author_id)),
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
