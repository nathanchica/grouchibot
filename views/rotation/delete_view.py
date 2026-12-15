import logging
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import discord

from data.party.constants import PartyMembershipType
from data.rotation.models import Rotation, RotationSlot, RotationTeam
from services.context import GuildContext
from services.errors import AdminPermissionError
from services.rotation.errors import RotationError, RotationErrorCode
from services.rotation.rotations import delete_server_rotation
from services.rotation.slots import delete_rotation_slot
from services.rotation.teams import delete_rotation_team
from services.rotation.types import (
    DeleteRotationResult,
    DeleteRotationSlotOutcome,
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
    format_rotation_slot_deleted_message,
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


def _resolve_non_negative_count(*, value: int | None, fallback: int, field_name: str) -> int:
    """Validates an optional non-negative integer count, rejecting booleans and negative numbers."""
    if value is None:
        return fallback
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be a non-negative integer")
    return value


class _ConfirmDeleteEntityButton(discord.ui.Button["_BaseGuardedDeleteConfirmView[Any]"]):
    """Danger confirmation button shared by team and slot deletion prompts."""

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


class _CancelDeleteEntityButton(discord.ui.Button["_BaseGuardedDeleteConfirmView[Any]"]):
    """Secondary cancel button shared by team and slot deletion prompts."""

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


class _BaseGuardedDeleteConfirmView[OutcomeT](_BaseRotationDeleteConfirmView):
    """Shared busy-lock, race-safe timeout, and error-routing lifecycle for team and slot delete prompts."""

    _context_label: str
    _deleted_title: str
    _unavailable_title: str

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        rotation: Rotation,
        is_ephemeral: bool,
        interaction: discord.Interaction | None,
        on_confirmed: Callable[[discord.Interaction, OutcomeT], Awaitable[None]] | None,
        on_unavailable: Callable[[discord.Interaction], Awaitable[None]] | None,
        timeout: float,
    ) -> None:
        if rotation.id is None:
            raise ValueError(f"rotation.id is required for {type(self).__name__}")
        super().__init__(
            view_ctx=view_ctx,
            is_ephemeral=is_ephemeral,
            interaction=interaction,
            timeout=timeout,
        )
        self.rotation = rotation
        self.rotation_id: RotationId = rotation.id
        self.on_confirmed = on_confirmed
        self.on_unavailable = on_unavailable
        self._is_busy = False
        self._resolved = False
        self._timeout_pending = False

        self.confirm_button = _ConfirmDeleteEntityButton()
        self.cancel_button = _CancelDeleteEntityButton()

    def _mark_resolved(self) -> None:
        # Clear any pending timeout once a terminal state (deleted, cancelled, unavailable, denied) completes.
        self._resolved = True
        self._timeout_pending = False

    def render_prompt_layout(self) -> None:
        """Builds and mounts the entity-specific deletion confirmation prompt."""
        raise NotImplementedError

    async def _perform_delete(
        self,
        *,
        ctx: GuildContext,
        actor: discord.User | discord.Member,
    ) -> OutcomeT:
        """Executes the underlying service deletion call for this prompt's target entity."""
        raise NotImplementedError

    def _apply_deleted_outcome(self, *, outcome: OutcomeT) -> str:
        """Updates cached model state after successful deletion and returns the status body text."""
        raise NotImplementedError

    def _unavailable_error_body(self, *, error: RotationError) -> str | None:
        """Returns terminal unavailable body text when the target disappeared, or None for recoverable errors."""
        raise NotImplementedError

    def _cancelled_body(self) -> str:
        """Returns body copy shown when the caller cancels deletion."""
        raise NotImplementedError

    def _timed_out_body(self) -> str:
        """Returns body copy shown when the confirmation window expires."""
        raise NotImplementedError

    def _log_delete_failure(self, *, guild_id: int) -> None:
        """Logs unexpected exceptions with target-specific identifiers."""
        raise NotImplementedError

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
        unavailable_body = self._unavailable_error_body(error=error)
        if unavailable_body is not None:
            # Target rotation, team, or slot disappeared concurrently: close with a terminal unavailable card.
            self._mark_resolved()
            self._finish_with_status(title=self._unavailable_title, body=unavailable_body)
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

        # Keep controls enabled for recoverable errors like running last-slot / last-slotted-team guards.
        await send_ephemeral_notice(
            interaction=interaction,
            message=format_rotation_error_message(error=error),
        )

    async def confirm_delete(self, *, interaction: discord.Interaction) -> None:
        """Executes the target deletion after authorization and updates the confirmation card."""
        # Ignore duplicate clicks once this prompt has resolved or while another delete request is running.
        if self._resolved or self._is_busy:
            return

        self._is_busy = True
        try:
            ctx = self.sync_guild_context(interaction=interaction)
            try:
                outcome = await self._perform_delete(ctx=ctx, actor=interaction.user)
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
                self._log_delete_failure(guild_id=ctx.guild_id)
                await send_ephemeral_notice(
                    interaction=interaction,
                    message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
                )
                return

            # Update cached model references, lock controls, and display the deletion summary.
            deleted_body = self._apply_deleted_outcome(outcome=outcome)
            self._mark_resolved()
            self._finish_with_status(title=self._deleted_title, body=deleted_body)
            await edit_view_from_interaction(interaction=interaction, view=self)
            if self.on_confirmed is not None:
                await self.on_confirmed(interaction, outcome)
        finally:
            self._is_busy = False
            # If the timeout timer fired while a transient failure was in flight, finalize timeout now.
            if self._timeout_pending and not self._resolved:
                await self._apply_timeout()

    async def cancel_delete(self, *, interaction: discord.Interaction) -> None:
        """Cancels deletion, disables controls, and renders the cancelled notice."""
        # Acknowledge cleanly if the prompt already finished or a delete request is mid-flight.
        if self._resolved or self._is_busy:
            if interaction.response.is_done() is not True:
                await interaction.response.defer()
            return

        self._mark_resolved()
        self._finish_with_status(title="Deletion Cancelled", body=self._cancelled_body())
        await edit_view_from_interaction(interaction=interaction, view=self)

    async def _apply_timeout(self) -> None:
        """Disables controls and edits the prompt message to show the timed-out state."""
        if self._resolved:
            return
        self._mark_resolved()
        self.disable_all()
        self.render_status_layout(title="Deletion Timed Out", body=self._timed_out_body())
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label=self._context_label,
        )

    async def on_timeout(self) -> None:
        """Disables controls and marks the delete prompt as timed out."""
        if self._resolved:
            return
        # Defer timeout finalization until an in-flight delete request finishes so states do not race.
        if self._is_busy:
            self._timeout_pending = True
            return
        await self._apply_timeout()


class TeamDeleteConfirmView(_BaseGuardedDeleteConfirmView[DeleteRotationTeamOutcome]):
    """Caller-only confirmation card with Confirm Delete and Cancel controls for `/rotation team remove`."""

    _context_label = "team delete confirmation"
    _deleted_title = "Team Deleted"
    _unavailable_title = "Team Unavailable"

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
        if team.id is None:
            raise ValueError("team.id is required for TeamDeleteConfirmView")
        resolved_slot_count = _resolve_non_negative_count(
            value=slot_count,
            fallback=len(team.slots),
            field_name="slot_count",
        )
        super().__init__(
            view_ctx=view_ctx,
            rotation=rotation,
            is_ephemeral=is_ephemeral,
            interaction=interaction,
            on_confirmed=on_confirmed,
            on_unavailable=on_unavailable,
            timeout=timeout,
        )
        self.team = team
        self.team_id: UUID = team.id
        self.slot_count = resolved_slot_count
        self.render_prompt_layout()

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

    async def _perform_delete(
        self,
        *,
        ctx: GuildContext,
        actor: discord.User | discord.Member,
    ) -> DeleteRotationTeamOutcome:
        return await delete_rotation_team(
            ctx=ctx,
            actor=actor,
            rotation=RotationRef.by_id(self.rotation_id),
            team_id=self.team_id,
        )

    def _apply_deleted_outcome(self, *, outcome: DeleteRotationTeamOutcome) -> str:
        self.rotation = outcome.rotation
        self.team = outcome.deleted_team
        self.slot_count = outcome.deleted_slot_count
        return format_rotation_team_deleted_message(outcome=outcome)

    def _unavailable_error_body(self, *, error: RotationError) -> str | None:
        if error.code is RotationErrorCode.ROTATION_NOT_FOUND:
            return ROTATION_NO_LONGER_EXISTS_ERROR
        if error.code is RotationErrorCode.TEAM_NOT_FOUND:
            # Render the known team name instead of formatting the raw UUID captured by TeamRef.by_id.
            escaped_team = escape_discord_text(text=self.team.name, escape_brackets=True)
            return f"Team **{escaped_team}** no longer exists in this rotation."
        return None

    def _cancelled_body(self) -> str:
        escaped_team = escape_discord_text(text=self.team.name, escape_brackets=True)
        escaped_rotation = escape_discord_text(text=self.rotation.party.name, escape_brackets=True)
        return f"Team **{escaped_team}** in **{escaped_rotation}** (`{self.rotation.party.alias}`) was not deleted."

    def _timed_out_body(self) -> str:
        escaped_team = escape_discord_text(text=self.team.name, escape_brackets=True)
        escaped_rotation = escape_discord_text(text=self.rotation.party.name, escape_brackets=True)
        return (
            f"Delete confirmation timed out. Team **{escaped_team}** in "
            f"**{escaped_rotation}** (`{self.rotation.party.alias}`) was not deleted."
        )

    def _log_delete_failure(self, *, guild_id: int) -> None:
        logger.exception(
            "Failed to delete team %s in rotation %s (server %s)",
            self.team_id,
            self.rotation_id,
            guild_id,
        )


class SlotDeleteConfirmView(_BaseGuardedDeleteConfirmView[DeleteRotationSlotOutcome]):
    """Caller-only confirmation card with Confirm Delete and Cancel controls for `/rotation slot remove`."""

    _context_label = "slot delete confirmation"
    _deleted_title = "Slot Deleted"
    _unavailable_title = "Slot Unavailable"

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        rotation: Rotation,
        team: RotationTeam,
        slot: RotationSlot,
        priority_count: int | None = None,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        on_confirmed: Callable[[discord.Interaction, DeleteRotationSlotOutcome], Awaitable[None]] | None = None,
        on_unavailable: Callable[[discord.Interaction], Awaitable[None]] | None = None,
        timeout: float = ROTATION_DELETE_TIMEOUT_SECONDS,
    ) -> None:
        if team.id is None:
            raise ValueError("team.id is required for SlotDeleteConfirmView")
        if slot.id is None:
            raise ValueError("slot.id is required for SlotDeleteConfirmView")
        resolved_priority_count = _resolve_non_negative_count(
            value=priority_count,
            fallback=len(slot.priorities),
            field_name="priority_count",
        )
        super().__init__(
            view_ctx=view_ctx,
            rotation=rotation,
            is_ephemeral=is_ephemeral,
            interaction=interaction,
            on_confirmed=on_confirmed,
            on_unavailable=on_unavailable,
            timeout=timeout,
        )
        self.team = team
        self.team_id: UUID = team.id
        self.slot = slot
        self.slot_id: UUID = slot.id
        self.priority_count = resolved_priority_count
        self.render_prompt_layout()

    def render_prompt_layout(self) -> None:
        """Builds and mounts the confirmation prompt listing slot, team, priority count, and cascade warning."""
        escaped_slot = escape_discord_text(text=self.slot.name, escape_brackets=True)
        escaped_team = escape_discord_text(text=self.team.name, escape_brackets=True)
        escaped_rotation = escape_discord_text(text=self.rotation.party.name, escape_brackets=True)
        priority_noun = "priority member" if self.priority_count == 1 else "priority members"
        prompt = (
            f"## Delete Slot {escaped_slot}?\n"
            f"Are you sure you want to permanently remove slot **{escaped_slot}** "
            f"({self.priority_count} {priority_noun}) from team **{escaped_team}** in "
            f"**{escaped_rotation}** (`{self.rotation.party.alias}`)?\n"
            "This will permanently delete this slot's priority list, shifts, and fill requests "
            "and cannot be undone."
        )
        self._mount_text_layout(content=prompt)

    async def _perform_delete(
        self,
        *,
        ctx: GuildContext,
        actor: discord.User | discord.Member,
    ) -> DeleteRotationSlotOutcome:
        return await delete_rotation_slot(
            ctx=ctx,
            actor=actor,
            rotation=RotationRef.by_id(self.rotation_id),
            slot_id=self.slot_id,
        )

    def _apply_deleted_outcome(self, *, outcome: DeleteRotationSlotOutcome) -> str:
        self.rotation = outcome.rotation
        self.team = outcome.team
        self.slot = outcome.deleted_slot
        self.priority_count = outcome.deleted_priority_count
        return format_rotation_slot_deleted_message(outcome=outcome)

    def _unavailable_error_body(self, *, error: RotationError) -> str | None:
        if error.code is RotationErrorCode.ROTATION_NOT_FOUND:
            return ROTATION_NO_LONGER_EXISTS_ERROR
        if error.code is RotationErrorCode.TEAM_NOT_FOUND:
            escaped_team = escape_discord_text(text=self.team.name, escape_brackets=True)
            return f"Team **{escaped_team}** no longer exists in this rotation."
        if error.code is RotationErrorCode.SLOT_NOT_FOUND:
            # Render known slot and team names instead of formatting the raw UUID captured by SlotRef.by_id.
            escaped_slot = escape_discord_text(text=self.slot.name, escape_brackets=True)
            escaped_team = escape_discord_text(text=self.team.name, escape_brackets=True)
            return f"Slot **{escaped_slot}** in team **{escaped_team}** no longer exists in this rotation."
        return None

    def _cancelled_body(self) -> str:
        escaped_slot = escape_discord_text(text=self.slot.name, escape_brackets=True)
        escaped_team = escape_discord_text(text=self.team.name, escape_brackets=True)
        escaped_rotation = escape_discord_text(text=self.rotation.party.name, escape_brackets=True)
        return (
            f"Slot **{escaped_slot}** in team **{escaped_team}** "
            f"(**{escaped_rotation}**, `{self.rotation.party.alias}`) was not deleted."
        )

    def _timed_out_body(self) -> str:
        escaped_slot = escape_discord_text(text=self.slot.name, escape_brackets=True)
        escaped_team = escape_discord_text(text=self.team.name, escape_brackets=True)
        escaped_rotation = escape_discord_text(text=self.rotation.party.name, escape_brackets=True)
        return (
            f"Delete confirmation timed out. Slot **{escaped_slot}** in team **{escaped_team}** "
            f"(**{escaped_rotation}**, `{self.rotation.party.alias}`) was not deleted."
        )

    def _log_delete_failure(self, *, guild_id: int) -> None:
        logger.exception(
            "Failed to delete slot %s in rotation %s (server %s)",
            self.slot_id,
            self.rotation_id,
            guild_id,
        )
