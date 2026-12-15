import logging
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import discord

from data.party.constants import PartyMembershipType
from data.rotation.models import Rotation, RotationTeam
from services.errors import AdminPermissionError
from services.rotation.errors import RotationError, RotationErrorCode
from services.rotation.rotations import delete_server_rotation
from services.rotation.teams import delete_rotation_team
from services.rotation.types import (
    DeleteRotationResult,
    DeleteRotationTeamOutcome,
    RotationId,
    RotationRef,
)
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from utils.text import escape_discord_text
from views.common import (
    CALLER_ONLY_CONTROL_ERROR,
    CALLER_ONLY_USER_CONTROL_ERROR,
    ViewContext,
    ViewContextMixin,
    authorize_caller_interaction,
    defer_and_authorize_caller_interaction,
    edit_view_from_interaction,
    safe_edit_layout_view,
    sanitize_db_error_message,
)
from views.rotation.formatting.common import (
    ROTATION_DELETE_TIMEOUT_SECONDS,
    ROTATION_NO_LONGER_EXISTS_ERROR,
)
from views.rotation.formatting.errors import format_rotation_error_message
from views.rotation.formatting.notices import (
    format_rotation_deleted_message,
    format_rotation_team_deleted_message,
)

logger = logging.getLogger(__name__)


class _BaseRotationDeleteConfirmView(ViewContextMixin, discord.ui.LayoutView):
    """Shared LayoutView scaffold for rotation and team delete confirmation prompts."""

    confirm_button: discord.ui.Button[Any]
    cancel_button: discord.ui.Button[Any]

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        is_ephemeral: bool,
        interaction: discord.Interaction | None,
        timeout: float,
    ) -> None:
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.is_ephemeral = is_ephemeral
        self.interaction = interaction
        self.message: discord.Message | None = None
        self.container: discord.ui.Container

    def _capture_message(self, *, interaction: discord.Interaction) -> None:
        # Remember public messages on the first click so timeout handling can disable buttons later.
        if not self.is_ephemeral and self.message is None and interaction.message is not None:
            self.message = interaction.message

    def _mount_text_layout(self, *, content: str) -> None:
        """Mounts one text block, a small divider, and the confirm/cancel button row."""
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(content),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(self.confirm_button, self.cancel_button),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def render_status_layout(self, *, title: str, body: str) -> None:
        """Replaces the prompt body with a terminal status notice and disabled controls."""
        self._mount_text_layout(content=f"## {title}\n{body}")

    def disable_all(self) -> None:
        """Disables both confirmation buttons."""
        self.confirm_button.disabled = True
        self.cancel_button.disabled = True

    def _finish_with_status(self, *, title: str, body: str) -> None:
        """Disables controls, stops listening for clicks, and renders the final status layout."""
        self.disable_all()
        self.stop()
        self.render_status_layout(title=title, body=body)


class _ConfirmDeleteRotationButton(discord.ui.Button["RotationDeleteConfirmView"]):
    def __init__(self) -> None:
        super().__init__(label="Confirm Delete", style=discord.ButtonStyle.danger)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        if not await defer_and_authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_CONTROL_ERROR,
        ):
            return

        ctx = view.sync_guild_context(interaction=interaction)
        try:
            result = await delete_server_rotation(
                ctx=ctx,
                actor=interaction.user,
                rotation=RotationRef.by_id(view.rotation_id),
            )
        except AdminPermissionError:
            await send_ephemeral_notice(
                interaction=interaction,
                message=ADMIN_PERMISSION_ERROR,
            )
            return
        except RotationError as err:
            if err.code is RotationErrorCode.ROTATION_NOT_FOUND:
                view._finish_with_status(
                    title="Rotation Unavailable",
                    body=ROTATION_NO_LONGER_EXISTS_ERROR,
                )
                await edit_view_from_interaction(interaction=interaction, view=view)
                if view.on_rotation_missing is not None:
                    await view.on_rotation_missing(interaction)
                return
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_rotation_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to delete rotation %s in server %s", view.rotation_id, ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        view.rotation = result.rotation
        view._finish_with_status(
            title="Rotation Deleted",
            body=format_rotation_deleted_message(rotation=result.rotation, role_warnings=result.role_warnings),
        )
        await edit_view_from_interaction(interaction=interaction, view=view)
        if view.on_confirmed is not None:
            await view.on_confirmed(interaction, result)


class _CancelDeleteRotationButton(discord.ui.Button["RotationDeleteConfirmView"]):
    def __init__(self) -> None:
        super().__init__(label="Cancel", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_CONTROL_ERROR,
        ):
            return

        escaped_name = escape_discord_text(text=view.rotation.party.name, escape_brackets=True)
        view._finish_with_status(
            title="Deletion Cancelled",
            body=f"Rotation **{escaped_name}** (`{view.rotation.party.alias}`) was not deleted.",
        )
        await edit_view_from_interaction(interaction=interaction, view=view)


class RotationDeleteConfirmView(_BaseRotationDeleteConfirmView):
    """Caller-only confirmation card with Confirm Delete and Cancel controls for `/rotation delete`."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        rotation: Rotation,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        on_confirmed: Callable[[discord.Interaction, DeleteRotationResult], Awaitable[None]] | None = None,
        on_rotation_missing: Callable[[discord.Interaction], Awaitable[None]] | None = None,
        timeout: float = ROTATION_DELETE_TIMEOUT_SECONDS,
    ) -> None:
        if rotation.id is None:
            raise ValueError("rotation.id is required for RotationDeleteConfirmView")
        super().__init__(
            view_ctx=view_ctx,
            is_ephemeral=is_ephemeral,
            interaction=interaction,
            timeout=timeout,
        )
        self.rotation = rotation
        self.rotation_id: RotationId = rotation.id
        self.on_confirmed = on_confirmed
        self.on_rotation_missing = on_rotation_missing

        self.confirm_button = _ConfirmDeleteRotationButton()
        self.cancel_button = _CancelDeleteRotationButton()
        self.render_prompt_layout()

    def render_prompt_layout(self) -> None:
        """Builds and mounts the confirmation prompt listing bound channel, teams, and roster size."""
        escaped_name = escape_discord_text(text=self.rotation.party.name, escape_brackets=True)
        team_count = len(self.rotation.teams)
        team_noun = "team" if team_count == 1 else "teams"
        member_count = sum(
            1 for member in self.rotation.party.members if member.membership_type == PartyMembershipType.PERMANENT
        )
        member_noun = "member" if member_count == 1 else "members"
        channel_part = (
            f"<#{self.rotation.party.channel_id}>"
            if self.rotation.party.channel_id is not None
            else "its bound channel"
        )
        prompt = (
            f"## Delete Rotation `{self.rotation.party.alias}`?\n"
            f"Are you sure you want to permanently delete **{escaped_name}** "
            f"(`{self.rotation.party.alias}`, bound to {channel_part}, "
            f"{team_count} {team_noun}, {member_count} roster {member_noun})?\n"
            "This will permanently delete all teams, slots, and shifts for this rotation and cannot be undone."
        )
        self._mount_text_layout(content=prompt)

    async def on_timeout(self) -> None:
        """Disables controls and marks the delete prompt as timed out."""
        self.disable_all()
        escaped_name = escape_discord_text(text=self.rotation.party.name, escape_brackets=True)
        self.render_status_layout(
            title="Deletion Timed Out",
            body=(
                f"Delete confirmation timed out. Rotation **{escaped_name}** "
                f"(`{self.rotation.party.alias}`) was not deleted."
            ),
        )
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="rotation delete confirmation",
        )


class _ConfirmDeleteTeamButton(discord.ui.Button["TeamDeleteConfirmView"]):
    def __init__(self) -> None:
        super().__init__(label="Confirm Delete", style=discord.ButtonStyle.danger)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        # Verify the clicker is the original command caller and defer before running the DB deletion.
        if not await defer_and_authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        await view.confirm_delete(interaction=interaction)


class _CancelDeleteTeamButton(discord.ui.Button["TeamDeleteConfirmView"]):
    def __init__(self) -> None:
        super().__init__(label="Cancel", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        await view.cancel_delete(interaction=interaction)


class TeamDeleteConfirmView(_BaseRotationDeleteConfirmView):
    """Caller-only confirmation card with Confirm Delete and Cancel controls for `/rotation team remove`."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        rotation: Rotation,
        team: RotationTeam,
        slot_count: int | None = None,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        on_confirmed: Callable[[discord.Interaction, DeleteRotationTeamOutcome], Awaitable[None]] | None = None,
        on_unavailable: Callable[[discord.Interaction], Awaitable[None]] | None = None,
        timeout: float = ROTATION_DELETE_TIMEOUT_SECONDS,
    ) -> None:
        if rotation.id is None:
            raise ValueError("rotation.id is required for TeamDeleteConfirmView")
        if team.id is None:
            raise ValueError("team.id is required for TeamDeleteConfirmView")
        if isinstance(slot_count, bool) or (
            slot_count is not None and (not isinstance(slot_count, int) or slot_count < 0)
        ):
            raise ValueError("slot_count must be a non-negative integer")
        super().__init__(
            view_ctx=view_ctx,
            is_ephemeral=is_ephemeral,
            interaction=interaction,
            timeout=timeout,
        )
        self.rotation = rotation
        self.rotation_id: RotationId = rotation.id
        self.team = team
        self.team_id: UUID = team.id
        self.slot_count: int = len(team.slots) if slot_count is None else slot_count
        self.on_confirmed = on_confirmed
        self.on_unavailable = on_unavailable
        self._is_busy = False
        self._resolved = False
        self._timeout_pending = False

        self.confirm_button = _ConfirmDeleteTeamButton()
        self.cancel_button = _CancelDeleteTeamButton()
        self.render_prompt_layout()

    def _mark_resolved(self) -> None:
        self._resolved = True
        self._timeout_pending = False

    def render_prompt_layout(self) -> None:
        """Builds and mounts the confirmation prompt listing team name, slot count, and cascade warning."""
        escaped_team = escape_discord_text(text=self.team.name, escape_brackets=True)
        escaped_rotation = escape_discord_text(text=self.rotation.party.name, escape_brackets=True)
        slot_noun = "slot" if self.slot_count == 1 else "slots"
        prompt = (
            f"## Delete Team {escaped_team}?\n"
            f"Are you sure you want to permanently remove **{escaped_team}** "
            f"({self.slot_count} {slot_noun}) from **{escaped_rotation}** (`{self.rotation.party.alias}`)?\n"
            "This will permanently delete this team's slots, priority lists, shifts, and fill requests "
            "and cannot be undone."
        )
        self._mount_text_layout(content=prompt)

    async def _close_permission_denied(
        self,
        *,
        interaction: discord.Interaction,
        message: str,
    ) -> None:
        """Locks the prompt after permission loss, updates the card, and notifies the caller."""
        self._mark_resolved()
        self._finish_with_status(title="Permission Denied", body=message)
        await edit_view_from_interaction(interaction=interaction, view=self)
        await send_ephemeral_notice(interaction=interaction, message=message)

    async def _handle_delete_error(
        self,
        *,
        interaction: discord.Interaction,
        error: RotationError,
    ) -> None:
        """Routes domain errors into terminal unavailable/permission states or transient ephemeral notices."""
        if error.code in (RotationErrorCode.ROTATION_NOT_FOUND, RotationErrorCode.TEAM_NOT_FOUND):
            # Target rotation or team disappeared concurrently: show a terminal unavailable card.
            self._mark_resolved()
            escaped_team = escape_discord_text(text=self.team.name, escape_brackets=True)
            unavailable_body = (
                ROTATION_NO_LONGER_EXISTS_ERROR
                if error.code is RotationErrorCode.ROTATION_NOT_FOUND
                else f"Team **{escaped_team}** no longer exists in this rotation."
            )
            self._finish_with_status(title="Team Unavailable", body=unavailable_body)
            await edit_view_from_interaction(interaction=interaction, view=self)
            if self.on_unavailable is not None:
                await self.on_unavailable(interaction)
            return

        if error.code is RotationErrorCode.PERMISSION_DENIED:
            await self._close_permission_denied(
                interaction=interaction,
                message=format_rotation_error_message(error=error),
            )
            return

        # Keep controls enabled for recoverable errors like the running last-slotted-team guard.
        await send_ephemeral_notice(
            interaction=interaction,
            message=format_rotation_error_message(error=error),
        )

    async def confirm_delete(self, *, interaction: discord.Interaction) -> None:
        """Executes the team deletion after authorization and updates the confirmation card."""
        # Ignore duplicate clicks once this prompt has resolved or while another delete call is running.
        if self._resolved or self._is_busy:
            return

        self._is_busy = True
        try:
            ctx = self.sync_guild_context(interaction=interaction)
            try:
                outcome = await delete_rotation_team(
                    ctx=ctx,
                    actor=interaction.user,
                    rotation=RotationRef.by_id(self.rotation_id),
                    team_id=self.team_id,
                )
            except AdminPermissionError:
                await self._close_permission_denied(
                    interaction=interaction,
                    message=ADMIN_PERMISSION_ERROR,
                )
                return
            except RotationError as err:
                await self._handle_delete_error(interaction=interaction, error=err)
                return
            except Exception as err:
                logger.exception(
                    "Failed to delete team %s in rotation %s (server %s)",
                    self.team_id,
                    self.rotation_id,
                    ctx.guild_id,
                )
                await send_ephemeral_notice(
                    interaction=interaction,
                    message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
                )
                return

            # Update cached model references, lock controls, and display the deletion summary.
            self.rotation = outcome.rotation
            self.team = outcome.deleted_team
            self.slot_count = outcome.deleted_slot_count
            self._mark_resolved()
            self._finish_with_status(
                title="Team Deleted",
                body=format_rotation_team_deleted_message(outcome=outcome),
            )
            await edit_view_from_interaction(interaction=interaction, view=self)
            if self.on_confirmed is not None:
                await self.on_confirmed(interaction, outcome)
        finally:
            self._is_busy = False
            # If the 60s timer fired during a transient failure, apply the timeout state now.
            if self._timeout_pending and not self._resolved:
                await self._apply_timeout()

    async def cancel_delete(self, *, interaction: discord.Interaction) -> None:
        """Cancels team deletion, disables controls, and renders the cancelled notice."""
        # Acknowledge cleanly if the prompt already finished or a delete request is mid-flight.
        if self._resolved or self._is_busy:
            if interaction.response.is_done() is not True:
                await interaction.response.defer()
            return

        self._mark_resolved()
        escaped_team = escape_discord_text(text=self.team.name, escape_brackets=True)
        escaped_rotation = escape_discord_text(text=self.rotation.party.name, escape_brackets=True)
        self._finish_with_status(
            title="Deletion Cancelled",
            body=(
                f"Team **{escaped_team}** in **{escaped_rotation}** (`{self.rotation.party.alias}`) was not deleted."
            ),
        )
        await edit_view_from_interaction(interaction=interaction, view=self)

    async def _apply_timeout(self) -> None:
        """Disables controls and edits the prompt message to show the timed-out state."""
        if self._resolved:
            return
        self._mark_resolved()
        self.disable_all()
        escaped_team = escape_discord_text(text=self.team.name, escape_brackets=True)
        escaped_rotation = escape_discord_text(text=self.rotation.party.name, escape_brackets=True)
        self.render_status_layout(
            title="Deletion Timed Out",
            body=(
                f"Delete confirmation timed out. Team **{escaped_team}** in "
                f"**{escaped_rotation}** (`{self.rotation.party.alias}`) was not deleted."
            ),
        )
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="team delete confirmation",
        )

    async def on_timeout(self) -> None:
        """Disables controls and marks the team delete prompt as timed out."""
        if self._resolved:
            return
        # Defer timeout finalization until an in-flight delete request finishes so states do not race.
        if self._is_busy:
            self._timeout_pending = True
            return
        await self._apply_timeout()
