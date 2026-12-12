import logging
from typing import Final, Literal, Self

import discord

from data.party.models import Party
from services.party.errors import PartyError, PartyErrorCode
from services.party.members import prepare_party_add, prepare_party_join
from services.party.mutations import prepare_party_delete, prepare_party_edit
from services.party.types import (
    AddPartyMembersOutcome,
    CreatePartyResult,
    DeletePartyResult,
    EditPartyResult,
    JoinPartyResult,
    PartyId,
    PartyRef,
)
from utils.constants import GENERIC_ERROR
from utils.interactions import (
    DeferredNoticeMode,
    edit_ephemeral_deferred_error,
    edit_original_view,
    send_deferred_ephemeral_notice,
    send_ephemeral_notice,
)
from utils.text import escape_discord_text
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    ViewContext,
    ViewContextMixin,
    authorize_caller_interaction,
    defer_and_authorize_caller_interaction,
    edit_view_from_interaction,
    sanitize_db_error_message,
)
from views.party.delete_view import PartyDeleteConfirmView
from views.party.formatting import (
    PARTY_NO_LONGER_EXISTS_ERROR,
    PARTY_VIEW_TIMEOUT_SECONDS,
    format_party_deleted_message,
    format_party_edited_message,
    format_party_error_message,
    format_party_joined_message,
    format_party_members_added_message,
    format_party_role_warnings,
)
from views.party.info_view import PartyInfoView
from views.party.modals import AddPartyMembersModal, CreatePartyModal, EditPartyModal, JoinPartyModal

logger = logging.getLogger(__name__)

LauncherMode = Literal["create", "edit", "join", "add"]

_PRIMARY_LABELS: Final[dict[LauncherMode, str]] = {
    "create": "Create Party",
    "edit": "Edit Party",
    "join": "Join Party",
    "add": "Add members",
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
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        if view.mode == "create":
            modal = CreatePartyModal(
                author_id=view.author_id,
                on_success=view.handle_create_submitted,
                response_mode="update_message",
            )
            await interaction.response.send_modal(modal)
            return

        if view.party_id is None:
            await send_ephemeral_notice(interaction=interaction, message=GENERIC_ERROR)
            return

        ctx = view.sync_guild_context(interaction=interaction)
        if view.mode == "edit":
            try:
                edit_ctx = await prepare_party_edit(
                    ctx=ctx,
                    actor=interaction.user,
                    party=PartyRef.by_id(view.party_id),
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
                party=edit_ctx.party,
                author_id=view.author_id,
                on_success=view.handle_edit_submitted,
                on_party_deleted=view.handle_party_missing,
                response_mode="update_message",
            )
            await interaction.response.send_modal(edit_modal)
            return

        if view.mode == "add":
            try:
                add_ctx = await prepare_party_add(
                    ctx=ctx,
                    actor=interaction.user,
                    party=PartyRef.by_id(view.party_id),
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
                logger.exception("Failed to prepare party add launcher for party %s", view.party_id)
                await send_ephemeral_notice(
                    interaction=interaction,
                    message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
                )
                return

            view.party = add_ctx.party
            add_modal = AddPartyMembersModal(
                party_id=view.party_id,
                party_alias=add_ctx.party.alias,
                author_id=view.author_id,
                on_success=view.handle_add_submitted,
                on_party_deleted=view.handle_party_missing,
                response_mode="update_message",
            )
            await interaction.response.send_modal(add_modal)
            return

        try:
            join_ctx = await prepare_party_join(
                ctx=ctx,
                actor=interaction.user,
                party=PartyRef.by_id(view.party_id),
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
            party_id=view.party_id,
            party_alias=join_ctx.party.alias,
            author_id=view.author_id,
            on_success=view.handle_join_submitted,
            on_party_deleted=view.handle_party_missing,
            response_mode="update_message",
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

        if not await defer_and_authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
            deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
        ):
            return

        if view.party_id is None:
            await edit_ephemeral_deferred_error(interaction=interaction, message=GENERIC_ERROR)
            return

        ctx = view.sync_guild_context(interaction=interaction)
        try:
            delete_ctx = await prepare_party_delete(
                ctx=ctx,
                actor=interaction.user,
                party=PartyRef.by_id(view.party_id),
            )
        except PartyError as err:
            if err.code is PartyErrorCode.PARTY_NOT_FOUND:
                await view.handle_party_missing(interaction, deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING)
                return
            await edit_ephemeral_deferred_error(
                interaction=interaction,
                message=format_party_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to prepare party delete launcher for party %s", view.party_id)
            await edit_ephemeral_deferred_error(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        confirm_view = PartyDeleteConfirmView(
            view_ctx=view.view_ctx,
            party=delete_ctx.party,
            is_ephemeral=True,
            interaction=interaction,
            on_confirmed=view.handle_party_deleted,
            on_party_missing=view.handle_party_missing_silent,
        )
        await edit_original_view(interaction=interaction, view=confirm_view)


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
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        view.disable_all()
        view.stop()
        cancelled_titles: dict[LauncherMode, tuple[str, str]] = {
            "create": ("Creation Cancelled", "Party creation was cancelled."),
            "edit": ("Edit Cancelled", "No changes were made to the party."),
            "join": ("Join Cancelled", "You did not join the party."),
            "add": ("Add Cancelled", "No members were added to the party."),
        }
        title, body = cancelled_titles[view.mode]
        view.render_status_layout(title=title, body=body)
        await edit_view_from_interaction(interaction=interaction, view=view)


class PartyLauncherView(ViewContextMixin, discord.ui.LayoutView):
    """Caller-only mention launcher card opening Create, Edit, or Join Party modals."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        mode: LauncherMode,
        party: Party | None = None,
        timeout: float = PARTY_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        if mode not in _PRIMARY_LABELS:
            raise ValueError(f"Unsupported party launcher mode: {mode!r}")
        if mode in {"edit", "join", "add"} and (party is None or party.id is None):
            raise ValueError(f"party with id is required for {mode!r} launcher mode")

        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.mode: LauncherMode = mode
        self.party = party
        self.party_id: PartyId | None = party.id if party is not None else None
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
        view_ctx: ViewContext,
        timeout: float = PARTY_VIEW_TIMEOUT_SECONDS,
    ) -> Self:
        return cls(
            view_ctx=view_ctx,
            mode="create",
            timeout=timeout,
        )

    @classmethod
    def for_edit(
        cls,
        *,
        view_ctx: ViewContext,
        party: Party,
        timeout: float = PARTY_VIEW_TIMEOUT_SECONDS,
    ) -> Self:
        return cls(
            view_ctx=view_ctx,
            mode="edit",
            party=party,
            timeout=timeout,
        )

    @classmethod
    def for_join(
        cls,
        *,
        view_ctx: ViewContext,
        party: Party,
        timeout: float = PARTY_VIEW_TIMEOUT_SECONDS,
    ) -> Self:
        return cls(
            view_ctx=view_ctx,
            mode="join",
            party=party,
            timeout=timeout,
        )

    @classmethod
    def for_add(
        cls,
        *,
        view_ctx: ViewContext,
        party: Party,
        timeout: float = PARTY_VIEW_TIMEOUT_SECONDS,
    ) -> Self:
        return cls(
            view_ctx=view_ctx,
            mode="add",
            party=party,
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
        if self.mode == "add":
            return (
                f"## [{escaped_alias}] Add members to {escaped_name}\n"
                "Click **Add members** below to open a form to add members to this party."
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

    async def handle_add_submitted(
        self,
        interaction: discord.Interaction,
        outcome: AddPartyMembersOutcome,
    ) -> None:
        self.party = outcome.party
        self.disable_all()
        self.stop()
        title = "Members Added" if outcome.added_user_ids else "No Members Added"
        self.render_status_layout(
            title=title,
            body=format_party_members_added_message(outcome=outcome),
        )
        await edit_view_from_interaction(interaction=interaction, view=self)

    async def handle_party_missing(
        self,
        interaction: discord.Interaction,
        *,
        deferred_mode: DeferredNoticeMode = DeferredNoticeMode.NONE,
    ) -> None:
        if self.message is None and interaction.message is not None:
            self.message = interaction.message
        self.disable_all()
        self.stop()
        self.render_status_layout(
            title="Party Unavailable",
            body=PARTY_NO_LONGER_EXISTS_ERROR,
        )
        await send_deferred_ephemeral_notice(
            interaction=interaction,
            message=PARTY_NO_LONGER_EXISTS_ERROR,
            deferred_mode=deferred_mode,
        )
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
