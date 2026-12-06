import logging
from typing import Final, Literal, Self

import discord
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.models import Party
from services.party.actions import (
    CreatePartyResult,
    DeletePartyResult,
    EditPartyResult,
    JoinPartyResult,
    prepare_party_delete,
    prepare_party_edit,
    prepare_party_join,
)
from services.party.errors import PartyError, PartyErrorCode
from utils.constants import GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from utils.text import escape_discord_text
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    authorize_caller_interaction,
    sanitize_db_error_message,
)
from views.party.delete_view import PartyDeleteConfirmView, edit_view_from_interaction
from views.party.formatting import (
    PARTY_EMBED_COLOR,
    PARTY_NO_LONGER_EXISTS_ERROR,
    PARTY_VIEW_TIMEOUT_SECONDS,
    format_party_deleted_message,
    format_party_edited_message,
    format_party_error_message,
    format_party_joined_message,
    format_party_role_warnings,
)
from views.party.info_view import PartyInfoView
from views.party.modals import CreatePartyModal, EditPartyModal, JoinPartyModal

logger = logging.getLogger(__name__)

LauncherMode = Literal["create", "edit", "join"]

_PRIMARY_LABELS: Final[dict[LauncherMode, str]] = {
    "create": "Create Party",
    "edit": "Edit Party",
    "join": "Join Party",
}


class _OpenModalLauncherButton(discord.ui.Button["PartyLauncherView"]):
    def __init__(self, *, mode: LauncherMode) -> None:
        super().__init__(label=_PRIMARY_LABELS[mode], style=discord.ButtonStyle.primary)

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

        if view.mode == "create":
            modal = CreatePartyModal(
                db=view.db,
                author_id=view.author_id,
                on_success=view.handle_create_submitted,
            )
            await interaction.response.send_modal(modal)
            return

        if view.party_id is None:
            await send_ephemeral_notice(interaction=interaction, message=GENERIC_ERROR)
            return

        if view.mode == "edit":
            try:
                edit_ctx = await prepare_party_edit(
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
                logger.exception("Failed to prepare party edit launcher for party %s", view.party_id)
                await send_ephemeral_notice(
                    interaction=interaction,
                    message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
                )
                return

            view.party = edit_ctx.party
            edit_modal = EditPartyModal(
                db=view.db,
                party=edit_ctx.party,
                author_id=view.author_id,
                on_success=view.handle_edit_submitted,
                on_party_deleted=view.handle_party_missing,
            )
            await interaction.response.send_modal(edit_modal)
            return

        try:
            join_ctx = await prepare_party_join(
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
            logger.exception("Failed to prepare party join launcher for party %s", view.party_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        view.party = join_ctx.party
        join_modal = JoinPartyModal(
            db=view.db,
            party_id=view.party_id,
            party_alias=join_ctx.party.alias,
            author_id=view.author_id,
            on_success=view.handle_join_submitted,
            on_party_deleted=view.handle_party_missing,
        )
        await interaction.response.send_modal(join_modal)


class _DeleteLauncherButton(discord.ui.Button["PartyLauncherView"]):
    def __init__(self) -> None:
        super().__init__(label="Delete", style=discord.ButtonStyle.danger)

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

        if view.party_id is None:
            await send_ephemeral_notice(interaction=interaction, message=GENERIC_ERROR)
            return

        try:
            delete_ctx = await prepare_party_delete(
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
            logger.exception("Failed to prepare party delete launcher for party %s", view.party_id)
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


class _CancelLauncherButton(discord.ui.Button["PartyLauncherView"]):
    def __init__(self) -> None:
        super().__init__(label="Cancel", style=discord.ButtonStyle.secondary)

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

        view.disable_all()
        view.stop()
        cancelled_titles: dict[LauncherMode, tuple[str, str]] = {
            "create": ("Creation Cancelled", "Party creation was cancelled."),
            "edit": ("Edit Cancelled", "No changes were made to the party."),
            "join": ("Join Cancelled", "You did not join the party."),
        }
        title, body = cancelled_titles[view.mode]
        view.render_status_layout(title=title, body=body)
        await edit_view_from_interaction(interaction=interaction, view=view)


class PartyLauncherView(discord.ui.LayoutView):
    """Caller-only mention launcher card opening Create, Edit, or Join Party modals."""

    def __init__(
        self,
        *,
        db: AsyncIOMotorDatabase,
        author_id: int,
        mode: LauncherMode,
        party: Party | None = None,
        embed_color: int = PARTY_EMBED_COLOR,
        guild: discord.Guild | None = None,
        bot: discord.Client | None = None,
        timeout: float = PARTY_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        if mode not in _PRIMARY_LABELS:
            raise ValueError(f"Unsupported party launcher mode: {mode!r}")
        if mode in {"edit", "join"} and (party is None or party.id is None):
            raise ValueError(f"party with _id is required for {mode!r} launcher mode")

        super().__init__(timeout=timeout)
        self.db = db
        self.author_id = author_id
        self.mode: LauncherMode = mode
        self.party = party
        self.party_id: ObjectId | None = party.id if party is not None else None
        self.embed_color = embed_color
        self.guild = guild
        self.bot = bot
        self.message: discord.Message | None = None

        self.primary_button = _OpenModalLauncherButton(mode=mode)
        self.delete_button: _DeleteLauncherButton | None = _DeleteLauncherButton() if mode == "edit" else None
        self.cancel_button = _CancelLauncherButton()
        self.container: discord.ui.Container
        self.render_launcher_layout()

    @classmethod
    def for_create(
        cls,
        *,
        db: AsyncIOMotorDatabase,
        author_id: int,
        embed_color: int = PARTY_EMBED_COLOR,
        guild: discord.Guild | None = None,
        bot: discord.Client | None = None,
        timeout: float = PARTY_VIEW_TIMEOUT_SECONDS,
    ) -> Self:
        return cls(
            db=db,
            author_id=author_id,
            mode="create",
            embed_color=embed_color,
            guild=guild,
            bot=bot,
            timeout=timeout,
        )

    @classmethod
    def for_edit(
        cls,
        *,
        db: AsyncIOMotorDatabase,
        author_id: int,
        party: Party,
        embed_color: int = PARTY_EMBED_COLOR,
        guild: discord.Guild | None = None,
        bot: discord.Client | None = None,
        timeout: float = PARTY_VIEW_TIMEOUT_SECONDS,
    ) -> Self:
        return cls(
            db=db,
            author_id=author_id,
            mode="edit",
            party=party,
            embed_color=embed_color,
            guild=guild,
            bot=bot,
            timeout=timeout,
        )

    @classmethod
    def for_join(
        cls,
        *,
        db: AsyncIOMotorDatabase,
        author_id: int,
        party: Party,
        embed_color: int = PARTY_EMBED_COLOR,
        guild: discord.Guild | None = None,
        bot: discord.Client | None = None,
        timeout: float = PARTY_VIEW_TIMEOUT_SECONDS,
    ) -> Self:
        return cls(
            db=db,
            author_id=author_id,
            mode="join",
            party=party,
            embed_color=embed_color,
            guild=guild,
            bot=bot,
            timeout=timeout,
        )

    def _build_prompt_text(self) -> str:
        if self.mode == "create":
            return "## Create a Party\nClick **Create Party** below to open the party setup form."
        assert self.party is not None
        escaped_alias = escape_discord_text(text=self.party.alias, escape_brackets=True)
        escaped_name = escape_discord_text(text=self.party.name, escape_brackets=True)
        if self.mode == "edit":
            return (
                f"## [{escaped_alias}] Edit {escaped_name}\n"
                "Click **Edit Party** below to update this party's settings, or **Delete** to remove it."
            )
        return (
            f"## [{escaped_alias}] Join {escaped_name}\n"
            "Click **Join Party** below to select permanent or temporary membership and an optional bio."
        )

    def _build_action_row(self) -> discord.ui.ActionRow:
        if self.delete_button is not None:
            return discord.ui.ActionRow(self.primary_button, self.delete_button, self.cancel_button)
        return discord.ui.ActionRow(self.primary_button, self.cancel_button)

    def render_launcher_layout(self) -> None:
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(self._build_prompt_text()),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            self._build_action_row(),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def render_status_layout(self, *, title: str, body: str) -> None:
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(f"## {title}\n{body}"),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            self._build_action_row(),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    async def handle_create_submitted(
        self,
        interaction: discord.Interaction,
        result: CreatePartyResult,
    ) -> None:
        self.disable_all()
        self.stop()
        guild = interaction.guild if interaction.guild is not None else self.guild
        bot = self.bot if self.bot is not None else getattr(interaction, "client", None)
        info_view = await PartyInfoView.from_party(
            db=self.db,
            author_id=self.author_id,
            party=result.party,
            embed_color=self.embed_color,
            guild=guild,
            bot=bot,
            fallback_user=interaction.user,
        )
        info_view.message = interaction.message or self.message
        await edit_view_from_interaction(interaction=interaction, view=info_view)
        warning_text = format_party_role_warnings(warnings=result.role_warnings)
        if warning_text is not None:
            await send_ephemeral_notice(interaction=interaction, message=warning_text)

    async def handle_edit_submitted(
        self,
        interaction: discord.Interaction,
        result: EditPartyResult,
    ) -> None:
        self.party = result.party
        self.disable_all()
        self.stop()
        self.render_status_layout(
            title="Party Updated",
            body=format_party_edited_message(result=result),
        )
        await edit_view_from_interaction(interaction=interaction, view=self)

    async def handle_join_submitted(
        self,
        interaction: discord.Interaction,
        result: JoinPartyResult,
    ) -> None:
        self.party = result.party
        self.disable_all()
        self.stop()
        self.render_status_layout(
            title="Joined Party",
            body=format_party_joined_message(result=result, actor_id=interaction.user.id),
        )
        await edit_view_from_interaction(interaction=interaction, view=self)

    async def handle_party_missing(self, interaction: discord.Interaction) -> None:
        if self.message is None and interaction.message is not None:
            self.message = interaction.message
        self.disable_all()
        self.stop()
        self.render_status_layout(
            title="Party Unavailable",
            body=PARTY_NO_LONGER_EXISTS_ERROR,
        )
        await send_ephemeral_notice(interaction=interaction, message=PARTY_NO_LONGER_EXISTS_ERROR)
        await self._safe_edit_view()

    async def handle_party_missing_silent(self, _interaction: discord.Interaction) -> None:
        self.disable_all()
        self.stop()
        self.render_status_layout(
            title="Party Unavailable",
            body=PARTY_NO_LONGER_EXISTS_ERROR,
        )
        await self._safe_edit_view()

    async def handle_party_deleted(
        self,
        _interaction: discord.Interaction,
        result: DeletePartyResult,
    ) -> None:
        self.party = result.party
        self.disable_all()
        self.stop()
        self.render_status_layout(
            title="Party Deleted",
            body=format_party_deleted_message(party=result.party, role_warnings=result.role_warnings),
        )
        await self._safe_edit_view()

    async def _safe_edit_view(self) -> None:
        if self.message is None:
            return
        try:
            await self.message.edit(view=self, allowed_mentions=discord.AllowedMentions.none())
        except (discord.NotFound, discord.HTTPException):
            logger.debug("Could not edit party launcher message %s", getattr(self.message, "id", None))

    def disable_all(self) -> None:
        self.primary_button.disabled = True
        if self.delete_button is not None:
            self.delete_button.disabled = True
        self.cancel_button.disabled = True

    async def on_timeout(self) -> None:
        self.disable_all()
        self.render_status_layout(
            title="Launcher Timed Out",
            body="This party prompt timed out. Run the command again to continue.",
        )
        await self._safe_edit_view()
