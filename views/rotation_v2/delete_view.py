"""Caller-only confirmation LayoutViews for deleting rotation v2 rotations, teams, and slots."""

import logging
from collections.abc import Awaitable, Callable, Sequence
from uuid import UUID

import discord

from services.context import GuildContext
from services.party.types import PartyRoleWarningCode
from services.rotation_v2.common import RotationActor, RotationRef, SlotRef, TeamRef
from services.rotation_v2.effects import RotationEffectDispatcher
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.rotations import DeleteRotationResult, RotationDeleteContext, delete_rotation
from services.rotation_v2.slots import DeleteSlotResult, SlotDeleteContext, delete_slot
from services.rotation_v2.teams import DeleteTeamResult, TeamDeleteContext, delete_team
from utils.constants import GENERIC_ERROR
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
from views.rotation_v2.common import (
    GuardedRotationViewMixin,
    build_interaction_membership_snapshot,
    edit_view_or_send_fallback_confirmation,
    invoke_optional_interaction_callback,
    invoke_optional_view_callback,
    resolve_rotation_actor,
    resolve_rotation_v2_dispatcher,
    run_optional_role_sync_callback,
    safe_edit_view_from_interaction,
)
from views.rotation_v2.formatting.common import (
    ROTATION_DELETE_TIMEOUT_SECONDS,
    ROTATION_NO_LONGER_EXISTS_ERROR,
    pluralize,
)
from views.rotation_v2.formatting.errors import format_rotation_v2_error_message
from views.rotation_v2.formatting.notices import (
    format_rotation_deleted_message,
    format_rotation_slot_deleted_message,
    format_rotation_team_deleted_message,
)

logger = logging.getLogger(__name__)


class _ConfirmDeleteButton(discord.ui.Button["_BaseGuardedDeleteConfirmView[object]"]):
    """Danger confirmation button shared by rotation, team, and slot delete prompts."""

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
            caller_error=view._caller_error,
        ):
            return

        await view.confirm_delete(interaction=interaction)


class _CancelDeleteButton(discord.ui.Button["_BaseGuardedDeleteConfirmView[object]"]):
    """Secondary cancel button shared by rotation, team, and slot delete prompts."""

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
            caller_error=view._caller_error,
        ):
            return

        await view.cancel_delete(interaction=interaction)


class _BaseGuardedDeleteConfirmView[ResultT](GuardedRotationViewMixin, ViewContextMixin, discord.ui.LayoutView):
    """Shared busy-lock, race-safe timeout, and error-routing scaffold for delete confirmation cards."""

    _context_label: str
    _deleted_title: str
    _unavailable_title: str
    _caller_error: str = CALLER_ONLY_USER_CONTROL_ERROR

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        rotation_id: UUID,
        is_ephemeral: bool,
        interaction: discord.Interaction | None,
        on_confirmed: Callable[[discord.Interaction, ResultT], Awaitable[None]] | None,
        on_unavailable: Callable[[discord.Interaction], Awaitable[None]] | None,
        dispatcher: RotationEffectDispatcher | None,
        timeout: float,
    ) -> None:
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.rotation_id = rotation_id
        self.is_ephemeral = is_ephemeral
        self.interaction = interaction
        self.on_confirmed = on_confirmed
        self.on_unavailable = on_unavailable
        self.dispatcher = dispatcher
        self._init_guard_state()

        self.confirm_button = _ConfirmDeleteButton()
        self.cancel_button = _CancelDeleteButton()
        self.container: discord.ui.Container

    def _mount_text_layout(self, *, content: str) -> None:
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(content),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(self.confirm_button, self.cancel_button),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def _finish_with_status(self, *, title: str, body: str) -> None:
        self._mark_resolved()
        self.disable_all()
        self.stop()
        self.render_status_layout(title=title, body=body)

    async def _perform_delete(
        self,
        *,
        ctx: GuildContext,
        actor: RotationActor,
        interaction: discord.Interaction,
    ) -> ResultT:
        raise NotImplementedError

    async def _apply_deleted_result(
        self,
        *,
        interaction: discord.Interaction,
        result: ResultT,
    ) -> str:
        raise NotImplementedError

    def _unavailable_error_body(self, *, error: RotationV2ServiceError) -> str | None:
        raise NotImplementedError

    def _cancelled_body(self) -> str:
        raise NotImplementedError

    def _timed_out_body(self) -> str:
        raise NotImplementedError

    def _log_delete_failure(self, *, guild_id: int) -> None:
        raise NotImplementedError

    async def _close_permission_denied(
        self,
        *,
        interaction: discord.Interaction,
        message: str,
    ) -> None:
        self._finish_with_status(title="Permission Denied", body=message)
        await safe_edit_view_from_interaction(
            interaction=interaction,
            view=self,
            context_label=self._context_label,
        )
        await send_ephemeral_notice(interaction=interaction, message=message)

    async def _handle_delete_error(
        self,
        *,
        interaction: discord.Interaction,
        error: RotationV2ServiceError,
    ) -> None:
        unavailable_body = self._unavailable_error_body(error=error)
        if unavailable_body is not None:
            # Target rotation, team, or slot disappeared concurrently: close with a terminal unavailable card.
            self._finish_with_status(title=self._unavailable_title, body=unavailable_body)
            await safe_edit_view_from_interaction(
                interaction=interaction,
                view=self,
                context_label=self._context_label,
            )
            await invoke_optional_interaction_callback(
                callback=self.on_unavailable,
                interaction=interaction,
                label=f"{self._context_label} unavailable",
            )
            return

        formatted = format_rotation_v2_error_message(error=error)
        if error.code is RotationV2ErrorCode.PERMISSION_DENIED:
            await self._close_permission_denied(interaction=interaction, message=formatted)
            return

        # Keep controls enabled for recoverable errors such as running last-slot / last-slotted-team guards.
        await send_ephemeral_notice(interaction=interaction, message=formatted)

    async def _apply_timeout(self) -> None:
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

    def render_prompt_layout(self) -> None:
        raise NotImplementedError

    def render_status_layout(self, *, title: str, body: str) -> None:
        """Replaces the prompt body with a terminal status notice and disabled controls."""
        self._mount_text_layout(content=f"## {title}\n{body}")

    def disable_all(self) -> None:
        """Disables both confirmation buttons."""
        self.confirm_button.disabled = True
        self.cancel_button.disabled = True

    async def confirm_delete(self, *, interaction: discord.Interaction) -> None:
        """Executes the deletion after caller authorization and updates the confirmation card."""
        if self._resolved or self._is_busy:
            return

        self._is_busy = True
        try:
            ctx = self.sync_guild_context(interaction=interaction)
            try:
                actor = await resolve_rotation_actor(server_id=ctx.guild_id, user=interaction.user)
                result = await self._perform_delete(
                    ctx=ctx,
                    actor=actor,
                    interaction=interaction,
                )
            except RotationV2ServiceError as err:
                await self._handle_delete_error(interaction=interaction, error=err)
                return
            except Exception as err:
                self._log_delete_failure(guild_id=ctx.guild_id)
                await send_ephemeral_notice(
                    interaction=interaction,
                    message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
                )
                return

            deleted_body = await self._apply_deleted_result(interaction=interaction, result=result)
            self._finish_with_status(title=self._deleted_title, body=deleted_body)
            await edit_view_or_send_fallback_confirmation(
                interaction=interaction,
                view=self,
                context_label=self._context_label,
                confirmation=deleted_body,
            )
            await invoke_optional_view_callback(
                callback=self.on_confirmed,
                interaction=interaction,
                result=result,
                label=f"{self._context_label} confirmed",
            )
        finally:
            await self._finish_busy_guard()

    async def cancel_delete(self, *, interaction: discord.Interaction) -> None:
        """Cancels deletion, disables controls, and renders the cancelled notice."""
        if self._resolved or self._is_busy:
            if interaction.response.is_done() is not True:
                await interaction.response.defer()
            return

        self._finish_with_status(title="Deletion Cancelled", body=self._cancelled_body())
        await edit_view_from_interaction(interaction=interaction, view=self)


class RotationDeleteConfirmView(_BaseGuardedDeleteConfirmView[DeleteRotationResult]):
    """Caller-only confirmation card for permanently deleting a rotation."""

    _context_label = "rotation delete confirmation"
    _deleted_title = "Rotation Deleted"
    _unavailable_title = "Rotation Unavailable"
    _caller_error = CALLER_ONLY_CONTROL_ERROR

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        context: RotationDeleteContext,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        on_deleted_role_cleanup: (
            Callable[[discord.Interaction, DeleteRotationResult], Awaitable[Sequence[PartyRoleWarningCode]]] | None
        ) = None,
        on_confirmed: Callable[[discord.Interaction, DeleteRotationResult], Awaitable[None]] | None = None,
        on_rotation_missing: Callable[[discord.Interaction], Awaitable[None]] | None = None,
        dispatcher: RotationEffectDispatcher | None = None,
        timeout: float = ROTATION_DELETE_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(
            view_ctx=view_ctx,
            rotation_id=context.summary.rotation.id,
            is_ephemeral=is_ephemeral,
            interaction=interaction,
            on_confirmed=on_confirmed,
            on_unavailable=on_rotation_missing,
            dispatcher=dispatcher,
            timeout=timeout,
        )
        self.context = context
        self.summary = context.summary
        self.rotation = context.summary.rotation
        self.on_deleted_role_cleanup = on_deleted_role_cleanup
        self.render_prompt_layout()

    async def _perform_delete(
        self,
        *,
        ctx: GuildContext,
        actor: RotationActor,
        interaction: discord.Interaction,
    ) -> DeleteRotationResult:
        return await delete_rotation(
            server_id=ctx.guild_id,
            actor=actor,
            rotation=RotationRef.by_id(self.rotation_id),
            now_utc=ctx.curr_time,
            dispatcher=resolve_rotation_v2_dispatcher(dispatcher=self.dispatcher),
        )

    async def _apply_deleted_result(
        self,
        *,
        interaction: discord.Interaction,
        result: DeleteRotationResult,
    ) -> str:
        self.rotation = result.rotation
        role_warnings = await run_optional_role_sync_callback(
            callback=self.on_deleted_role_cleanup,
            interaction=interaction,
            result=result,
            label="post-delete role cleanup",
        )
        return format_rotation_deleted_message(result=result, role_warnings=role_warnings)

    def _unavailable_error_body(self, *, error: RotationV2ServiceError) -> str | None:
        if error.code is RotationV2ErrorCode.ROTATION_NOT_FOUND:
            return ROTATION_NO_LONGER_EXISTS_ERROR
        return None

    def _cancelled_body(self) -> str:
        escaped_name = escape_discord_text(text=self.rotation.name, escape_brackets=True)
        return f"Rotation **{escaped_name}** (`{self.rotation.alias}`) was not deleted."

    def _timed_out_body(self) -> str:
        escaped_name = escape_discord_text(text=self.rotation.name, escape_brackets=True)
        return f"Delete confirmation timed out. Rotation **{escaped_name}** (`{self.rotation.alias}`) was not deleted."

    def _log_delete_failure(self, *, guild_id: int) -> None:
        logger.exception("Failed to delete rotation %s in server %s", self.rotation_id, guild_id)

    def render_prompt_layout(self) -> None:
        """Builds and mounts the confirmation prompt listing bound channel, teams, and roster size."""
        escaped_name = escape_discord_text(text=self.rotation.name, escape_brackets=True)
        team_count = self.summary.team_count
        team_noun = pluralize(count=team_count, singular="team")
        member_count = self.summary.member_count
        member_noun = pluralize(count=member_count, singular="member")
        prompt = (
            f"## Delete Rotation `{self.rotation.alias}`?\n"
            f"Are you sure you want to permanently delete **{escaped_name}** "
            f"(`{self.rotation.alias}`, bound to <#{self.rotation.channel_id}>, "
            f"{team_count} {team_noun}, {member_count} roster {member_noun})?\n"
            "This will permanently delete all teams, slots, and shifts for this rotation and cannot be undone."
        )
        self._mount_text_layout(content=prompt)


class TeamDeleteConfirmView(_BaseGuardedDeleteConfirmView[DeleteTeamResult]):
    """Caller-only confirmation card for permanently deleting a rotation team."""

    _context_label = "team delete confirmation"
    _deleted_title = "Team Deleted"
    _unavailable_title = "Team Unavailable"

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        context: TeamDeleteContext,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        on_confirmed: Callable[[discord.Interaction, DeleteTeamResult], Awaitable[None]] | None = None,
        on_unavailable: Callable[[discord.Interaction], Awaitable[None]] | None = None,
        dispatcher: RotationEffectDispatcher | None = None,
        timeout: float = ROTATION_DELETE_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(
            view_ctx=view_ctx,
            rotation_id=context.rotation.id,
            is_ephemeral=is_ephemeral,
            interaction=interaction,
            on_confirmed=on_confirmed,
            on_unavailable=on_unavailable,
            dispatcher=dispatcher,
            timeout=timeout,
        )
        self.context = context
        self.rotation = context.rotation
        self.team = context.team
        self.team_id = context.team.id
        self.slot_count = context.slot_count
        self.render_prompt_layout()

    async def _perform_delete(
        self,
        *,
        ctx: GuildContext,
        actor: RotationActor,
        interaction: discord.Interaction,
    ) -> DeleteTeamResult:
        return await delete_team(
            server_id=ctx.guild_id,
            actor=actor,
            rotation=RotationRef.by_id(self.rotation_id),
            team=TeamRef.by_id(self.team_id),
            now_utc=ctx.curr_time,
            membership=build_interaction_membership_snapshot(
                guild=ctx.guild,
                server_id=ctx.guild_id,
                user=interaction.user,
            ),
            dispatcher=resolve_rotation_v2_dispatcher(dispatcher=self.dispatcher),
        )

    async def _apply_deleted_result(
        self,
        *,
        interaction: discord.Interaction,
        result: DeleteTeamResult,
    ) -> str:
        self.rotation = result.rotation
        self.team = result.deleted_team
        self.slot_count = result.deleted_slot_count
        return format_rotation_team_deleted_message(result=result)

    def _unavailable_error_body(self, *, error: RotationV2ServiceError) -> str | None:
        if error.code is RotationV2ErrorCode.ROTATION_NOT_FOUND:
            return ROTATION_NO_LONGER_EXISTS_ERROR
        if error.code is RotationV2ErrorCode.TEAM_NOT_FOUND:
            escaped_team = escape_discord_text(text=self.team.name, escape_brackets=True)
            return f"Team **{escaped_team}** no longer exists in this rotation."
        return None

    def _cancelled_body(self) -> str:
        escaped_team = escape_discord_text(text=self.team.name, escape_brackets=True)
        escaped_rotation = escape_discord_text(text=self.rotation.name, escape_brackets=True)
        return f"Team **{escaped_team}** in **{escaped_rotation}** (`{self.rotation.alias}`) was not deleted."

    def _timed_out_body(self) -> str:
        escaped_team = escape_discord_text(text=self.team.name, escape_brackets=True)
        escaped_rotation = escape_discord_text(text=self.rotation.name, escape_brackets=True)
        return (
            f"Delete confirmation timed out. Team **{escaped_team}** in "
            f"**{escaped_rotation}** (`{self.rotation.alias}`) was not deleted."
        )

    def _log_delete_failure(self, *, guild_id: int) -> None:
        logger.exception(
            "Failed to delete team %s in rotation %s (server %s)",
            self.team_id,
            self.rotation_id,
            guild_id,
        )

    def render_prompt_layout(self) -> None:
        """Builds and mounts the confirmation prompt listing team name, slot count, and cascade warning."""
        escaped_team = escape_discord_text(text=self.team.name, escape_brackets=True)
        escaped_rotation = escape_discord_text(text=self.rotation.name, escape_brackets=True)
        slot_noun = pluralize(count=self.slot_count, singular="slot")
        prompt = (
            f"## Delete Team {escaped_team}?\n"
            f"Are you sure you want to permanently remove **{escaped_team}** "
            f"({self.slot_count} {slot_noun}) from **{escaped_rotation}** (`{self.rotation.alias}`)?\n"
            "This will permanently delete this team's slots, priority lists, shifts, and fill requests "
            "and cannot be undone."
        )
        self._mount_text_layout(content=prompt)


class SlotDeleteConfirmView(_BaseGuardedDeleteConfirmView[DeleteSlotResult]):
    """Caller-only confirmation card for permanently deleting a rotation slot."""

    _context_label = "slot delete confirmation"
    _deleted_title = "Slot Deleted"
    _unavailable_title = "Slot Unavailable"

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        context: SlotDeleteContext,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        on_confirmed: Callable[[discord.Interaction, DeleteSlotResult], Awaitable[None]] | None = None,
        on_unavailable: Callable[[discord.Interaction], Awaitable[None]] | None = None,
        dispatcher: RotationEffectDispatcher | None = None,
        timeout: float = ROTATION_DELETE_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(
            view_ctx=view_ctx,
            rotation_id=context.rotation.id,
            is_ephemeral=is_ephemeral,
            interaction=interaction,
            on_confirmed=on_confirmed,
            on_unavailable=on_unavailable,
            dispatcher=dispatcher,
            timeout=timeout,
        )
        self.context = context
        self.rotation = context.rotation
        self.team = context.team
        self.team_id = context.team.id
        self.slot = context.slot
        self.slot_id = context.slot.id
        self.priority_count = context.priority_count
        self.render_prompt_layout()

    async def _perform_delete(
        self,
        *,
        ctx: GuildContext,
        actor: RotationActor,
        interaction: discord.Interaction,
    ) -> DeleteSlotResult:
        return await delete_slot(
            server_id=ctx.guild_id,
            actor=actor,
            rotation=RotationRef.by_id(self.rotation_id),
            slot=SlotRef.by_id(self.slot_id),
            now_utc=ctx.curr_time,
            membership=build_interaction_membership_snapshot(
                guild=ctx.guild,
                server_id=ctx.guild_id,
                user=interaction.user,
            ),
            dispatcher=resolve_rotation_v2_dispatcher(dispatcher=self.dispatcher),
        )

    async def _apply_deleted_result(
        self,
        *,
        interaction: discord.Interaction,
        result: DeleteSlotResult,
    ) -> str:
        self.rotation = result.rotation
        self.team = result.team
        self.slot = result.deleted_slot
        self.priority_count = len(result.deleted_slot.priority_user_ids)
        return format_rotation_slot_deleted_message(result=result)

    def _unavailable_error_body(self, *, error: RotationV2ServiceError) -> str | None:
        if error.code is RotationV2ErrorCode.ROTATION_NOT_FOUND:
            return ROTATION_NO_LONGER_EXISTS_ERROR
        if error.code is RotationV2ErrorCode.TEAM_NOT_FOUND:
            escaped_team = escape_discord_text(text=self.team.name, escape_brackets=True)
            return f"Team **{escaped_team}** no longer exists in this rotation."
        if error.code is RotationV2ErrorCode.SLOT_NOT_FOUND:
            escaped_slot = escape_discord_text(text=self.slot.name, escape_brackets=True)
            escaped_team = escape_discord_text(text=self.team.name, escape_brackets=True)
            return f"Slot **{escaped_slot}** in team **{escaped_team}** no longer exists in this rotation."
        return None

    def _cancelled_body(self) -> str:
        escaped_slot = escape_discord_text(text=self.slot.name, escape_brackets=True)
        escaped_team = escape_discord_text(text=self.team.name, escape_brackets=True)
        escaped_rotation = escape_discord_text(text=self.rotation.name, escape_brackets=True)
        return (
            f"Slot **{escaped_slot}** in team **{escaped_team}** "
            f"(**{escaped_rotation}**, `{self.rotation.alias}`) was not deleted."
        )

    def _timed_out_body(self) -> str:
        escaped_slot = escape_discord_text(text=self.slot.name, escape_brackets=True)
        escaped_team = escape_discord_text(text=self.team.name, escape_brackets=True)
        escaped_rotation = escape_discord_text(text=self.rotation.name, escape_brackets=True)
        return (
            f"Delete confirmation timed out. Slot **{escaped_slot}** in team **{escaped_team}** "
            f"(**{escaped_rotation}**, `{self.rotation.alias}`) was not deleted."
        )

    def _log_delete_failure(self, *, guild_id: int) -> None:
        logger.exception(
            "Failed to delete slot %s in rotation %s (server %s)",
            self.slot_id,
            self.rotation_id,
            guild_id,
        )

    def render_prompt_layout(self) -> None:
        """Builds and mounts the confirmation prompt listing slot, team, priority count, and cascade warning."""
        escaped_slot = escape_discord_text(text=self.slot.name, escape_brackets=True)
        escaped_team = escape_discord_text(text=self.team.name, escape_brackets=True)
        escaped_rotation = escape_discord_text(text=self.rotation.name, escape_brackets=True)
        priority_noun = pluralize(count=self.priority_count, singular="priority member")
        prompt = (
            f"## Delete Slot {escaped_slot}?\n"
            f"Are you sure you want to permanently remove slot **{escaped_slot}** "
            f"({self.priority_count} {priority_noun}) from team **{escaped_team}** in "
            f"**{escaped_rotation}** (`{self.rotation.alias}`)?\n"
            "This will permanently delete this slot's priority list, shifts, and fill requests "
            "and cannot be undone."
        )
        self._mount_text_layout(content=prompt)
