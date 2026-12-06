import logging
from collections.abc import Awaitable, Callable

import discord
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.models import Party
from services.party.actions import DeletePartyResult, delete_server_party
from services.party.errors import PartyError, PartyErrorCode
from utils.constants import GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from utils.text import escape_discord_text
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    authorize_caller_interaction,
    sanitize_db_error_message,
)
from views.party.formatting import (
    PARTY_DELETE_TIMEOUT_SECONDS,
    PARTY_EMBED_COLOR,
    PARTY_NO_LONGER_EXISTS_ERROR,
    format_party_deleted_message,
    format_party_error_message,
)

logger = logging.getLogger(__name__)


async def edit_view_from_interaction(
    *,
    interaction: discord.Interaction,
    view: discord.ui.LayoutView,
) -> None:
    """Updates the source message of a component or modal interaction with `view` without pinging."""
    if interaction.response.is_done() is True:
        await interaction.edit_original_response(
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    else:
        await interaction.response.edit_message(
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def safe_edit_layout_view(
    *,
    view: discord.ui.LayoutView,
    is_ephemeral: bool,
    message: discord.Message | None,
    interaction: discord.Interaction | None,
    context_label: str,
) -> None:
    """Updates a public message or ephemeral original interaction response, ignoring Discord HTTP errors."""
    if not is_ephemeral and message is not None:
        try:
            await message.edit(view=view, allowed_mentions=discord.AllowedMentions.none())
        except (discord.NotFound, discord.HTTPException):
            logger.debug("Could not edit %s message %s", context_label, getattr(message, "id", None))
        return

    if interaction is None:
        return
    try:
        await interaction.edit_original_response(view=view, allowed_mentions=discord.AllowedMentions.none())
    except (discord.NotFound, discord.HTTPException):
        logger.debug("Could not edit %s original response", context_label)


class _ConfirmDeleteButton(discord.ui.Button["PartyDeleteConfirmView"]):
    def __init__(self) -> None:
        super().__init__(label="Confirm Delete", style=discord.ButtonStyle.danger)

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
            result = await delete_server_party(
                db=view.db,
                guild_id=interaction.guild.id,
                actor=interaction.user,
                party_id=view.party_id,
                guild=interaction.guild,
            )
        except PartyError as err:
            if err.code is PartyErrorCode.PARTY_NOT_FOUND:
                view.disable_all()
                view.stop()
                view.render_status_layout(
                    title="Party Unavailable",
                    body=PARTY_NO_LONGER_EXISTS_ERROR,
                )
                await edit_view_from_interaction(interaction=interaction, view=view)
                if view.on_party_missing is not None:
                    await view.on_party_missing(interaction)
                return
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_party_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to delete party %s in server %s", view.party_id, interaction.guild.id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        view.party = result.party
        view.disable_all()
        view.stop()
        view.render_status_layout(
            title="Party Deleted",
            body=format_party_deleted_message(party=result.party, role_warnings=result.role_warnings),
        )
        await edit_view_from_interaction(interaction=interaction, view=view)
        if view.on_confirmed is not None:
            await view.on_confirmed(interaction, result)


class _CancelDeleteButton(discord.ui.Button["PartyDeleteConfirmView"]):
    def __init__(self) -> None:
        super().__init__(label="Cancel", style=discord.ButtonStyle.secondary)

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

        escaped_name = escape_discord_text(text=view.party.name, escape_brackets=True)
        view.disable_all()
        view.stop()
        view.render_status_layout(
            title="Deletion Cancelled",
            body=f"Party **{escaped_name}** (`{view.party.alias}`) was not deleted.",
        )
        await edit_view_from_interaction(interaction=interaction, view=view)


class PartyDeleteConfirmView(discord.ui.LayoutView):
    """Caller-only confirmation card with Confirm Delete and Cancel controls."""

    def __init__(
        self,
        *,
        db: AsyncIOMotorDatabase,
        author_id: int,
        party: Party,
        embed_color: int = PARTY_EMBED_COLOR,
        is_ephemeral: bool = False,
        interaction: discord.Interaction | None = None,
        on_confirmed: Callable[[discord.Interaction, DeletePartyResult], Awaitable[None]] | None = None,
        on_party_missing: Callable[[discord.Interaction], Awaitable[None]] | None = None,
        timeout: float = PARTY_DELETE_TIMEOUT_SECONDS,
    ) -> None:
        if party.id is None:
            raise ValueError("party._id is required for PartyDeleteConfirmView")
        super().__init__(timeout=timeout)
        self.db = db
        self.author_id = author_id
        self.party = party
        self.party_id: ObjectId = party.id
        self.embed_color = embed_color
        self.is_ephemeral = is_ephemeral
        self.interaction: discord.Interaction | None = interaction
        self.on_confirmed = on_confirmed
        self.on_party_missing = on_party_missing
        self.message: discord.Message | None = None

        self.confirm_button = _ConfirmDeleteButton()
        self.cancel_button = _CancelDeleteButton()
        self.container: discord.ui.Container
        self.render_prompt_layout()

    def render_prompt_layout(self) -> None:
        escaped_name = escape_discord_text(text=self.party.name, escape_brackets=True)
        member_count = len(self.party.members)
        noun = "member" if member_count == 1 else "members"
        prompt = (
            f"## Delete Party `{self.party.alias}`?\n"
            f"Are you sure you want to permanently delete **{escaped_name}** "
            f"(`{self.party.alias}`, {member_count} {noun})? This cannot be undone."
        )
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(prompt),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(self.confirm_button, self.cancel_button),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def render_status_layout(self, *, title: str, body: str) -> None:
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(f"## {title}\n{body}"),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(self.confirm_button, self.cancel_button),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def disable_all(self) -> None:
        self.confirm_button.disabled = True
        self.cancel_button.disabled = True

    async def on_timeout(self) -> None:
        self.disable_all()
        escaped_name = escape_discord_text(text=self.party.name, escape_brackets=True)
        self.render_status_layout(
            title="Deletion Timed Out",
            body=f"Delete confirmation timed out. Party **{escaped_name}** (`{self.party.alias}`) was not deleted.",
        )
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="party delete confirmation",
        )
