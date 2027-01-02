"""Static and confirmation Components V2 LayoutViews for rotation v2 slot overrides."""

import logging
from collections.abc import Awaitable, Callable

import discord

from services.rotation_v2.common import RotationRef, SlotRef
from services.rotation_v2.effects import RotationEffectDispatcher
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.overrides.assign import AssignSlotResult
from services.rotation_v2.overrides.swap import SwapSlotsResult
from services.rotation_v2.overrides.unassign import SlotUnassignContext, UnassignSlotResult, unassign_slot
from utils.constants import GENERIC_ERROR
from utils.discord_text import escape_discord_text
from utils.interactions import send_ephemeral_notice
from views.components import build_user_allowed_mentions, edit_view_from_interaction, safe_edit_layout_view
from views.context import ViewContext, ViewContextMixin
from views.formatting import sanitize_db_error_message
from views.interaction_auth import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    authorize_caller_interaction,
    defer_and_authorize_caller_interaction,
)
from views.rotation_v2.common import (
    GuardedRotationViewMixin,
    build_interaction_membership_snapshot,
    edit_view_or_send_fallback_confirmation,
    invoke_optional_interaction_callback,
    invoke_optional_view_callback,
    resolve_rotation_actor,
    resolve_rotation_v2_dispatcher,
    safe_edit_view_from_interaction,
)
from views.rotation_v2.formatting.common import (
    ROTATION_DELETE_TIMEOUT_SECONDS,
    ROTATION_EMBED_COLOR,
    ROTATION_NO_LONGER_EXISTS_ERROR,
)
from views.rotation_v2.formatting.errors import format_rotation_v2_error_message
from views.rotation_v2.formatting.overrides import (
    build_rotation_slots_swapped_sections,
    format_rotation_slot_assigned_card,
    format_rotation_slot_unassign_confirm_card,
    format_rotation_slot_unassigned_card,
)

logger = logging.getLogger(__name__)


class _ConfirmUnassignSlotButton(discord.ui.Button["RotationSlotUnassignConfirmView"]):
    def __init__(self) -> None:
        super().__init__(label="Confirm Unassign", style=discord.ButtonStyle.danger)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        if not await defer_and_authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        await view.confirm_unassign(interaction=interaction)


class _CancelUnassignSlotButton(discord.ui.Button["RotationSlotUnassignConfirmView"]):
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

        await view.cancel_unassign(interaction=interaction)


def build_rotation_slot_assigned_view(
    *,
    result: AssignSlotResult,
    has_multiple_teams: bool = False,
    embed_color: int = ROTATION_EMBED_COLOR,
) -> tuple[discord.ui.LayoutView, discord.AllowedMentions]:
    """Builds the public `/rotation slot assign` LayoutView and conditional target `AllowedMentions`."""
    view = RotationSlotAssignedView(
        result=result,
        has_multiple_teams=has_multiple_teams,
        embed_color=embed_color,
    )
    return view, view.allowed_mentions


def build_rotation_slot_unassigned_view(
    *,
    result: UnassignSlotResult,
    has_multiple_teams: bool = False,
    embed_color: int = ROTATION_EMBED_COLOR,
) -> discord.ui.LayoutView:
    """Builds the non-pinging public `/rotation slot unassign` LayoutView."""
    return RotationSlotUnassignedView(
        result=result,
        has_multiple_teams=has_multiple_teams,
        embed_color=embed_color,
    )


def build_rotation_slots_swapped_view(
    *,
    result: SwapSlotsResult,
    has_multiple_teams: bool = False,
    embed_color: int = ROTATION_EMBED_COLOR,
) -> tuple[discord.ui.LayoutView, discord.AllowedMentions]:
    """Builds the public `/rotation slot swap` LayoutView and active-holder-only `AllowedMentions`."""
    view = RotationSlotsSwappedView(
        result=result,
        has_multiple_teams=has_multiple_teams,
        embed_color=embed_color,
    )
    return view, view.allowed_mentions


class RotationSlotAssignedView(discord.ui.LayoutView):
    """Static public announcement card shown when a running rotation slot is manually assigned."""

    def __init__(
        self,
        *,
        result: AssignSlotResult,
        has_multiple_teams: bool = False,
        embed_color: int = ROTATION_EMBED_COLOR,
    ) -> None:
        super().__init__(timeout=None)
        self.result = result
        self.has_multiple_teams = has_multiple_teams
        self.embed_color = embed_color

        card_text = format_rotation_slot_assigned_card(
            result=result,
            has_multiple_teams=has_multiple_teams,
        )
        # Only ping the assigned player when the shift starts immediately or within the 15-minute lead window.
        if (result.is_immediate or result.is_imminent) and f"<@{result.assigned_user_id}>" in card_text:
            self.allowed_mentions = build_user_allowed_mentions(user_ids=(result.assigned_user_id,))
        else:
            self.allowed_mentions = discord.AllowedMentions.none()

        self.container = discord.ui.Container(
            discord.ui.TextDisplay(card_text),
            accent_color=self.embed_color,
        )
        self.add_item(self.container)


class RotationSlotUnassignedView(discord.ui.LayoutView):
    """Static non-pinging public announcement card shown when a running rotation slot is unassigned."""

    def __init__(
        self,
        *,
        result: UnassignSlotResult,
        has_multiple_teams: bool = False,
        embed_color: int = ROTATION_EMBED_COLOR,
    ) -> None:
        super().__init__(timeout=None)
        self.result = result
        self.has_multiple_teams = has_multiple_teams
        self.embed_color = embed_color

        card_text = format_rotation_slot_unassigned_card(
            result=result,
            has_multiple_teams=has_multiple_teams,
        )
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(card_text),
            accent_color=self.embed_color,
        )
        self.add_item(self.container)


class RotationSlotsSwappedView(discord.ui.LayoutView):
    """Static public announcement card shown when two running rotation slots are swapped or moved."""

    def __init__(
        self,
        *,
        result: SwapSlotsResult,
        has_multiple_teams: bool = False,
        embed_color: int = ROTATION_EMBED_COLOR,
    ) -> None:
        super().__init__(timeout=None)
        self.result = result
        self.has_multiple_teams = has_multiple_teams
        self.embed_color = embed_color

        sections = build_rotation_slots_swapped_sections(
            result=result,
            has_multiple_teams=has_multiple_teams,
        )
        # Allow pings strictly for the actively moved holders rendered in the summary, never displaced users.
        candidate_ids = tuple(
            dict.fromkeys(
                uid
                for uid in (result.moved_from_a_user_id, result.moved_from_b_user_id)
                if uid is not None and f"<@{uid}>" in sections.summary_text
            )
        )
        self.allowed_mentions = (
            build_user_allowed_mentions(user_ids=candidate_ids) if candidate_ids else discord.AllowedMentions.none()
        )

        container_items: list[discord.ui.Item] = [discord.ui.TextDisplay(sections.summary_text)]
        if sections.displaced_text is not None:
            container_items.extend(
                (
                    discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
                    discord.ui.TextDisplay(sections.displaced_text),
                )
            )

        self.container = discord.ui.Container(
            *container_items,
            accent_color=self.embed_color,
        )
        self.add_item(self.container)


class RotationSlotUnassignConfirmView(GuardedRotationViewMixin, ViewContextMixin, discord.ui.LayoutView):
    """Caller-only confirmation card before vacating blocks via `/rotation slot unassign`."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        context: SlotUnassignContext,
        has_multiple_teams: bool = False,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        on_confirmed: Callable[[discord.Interaction, UnassignSlotResult], Awaitable[None]] | None = None,
        on_unavailable: Callable[[discord.Interaction], Awaitable[None]] | None = None,
        dispatcher: RotationEffectDispatcher | None = None,
        timeout: float = ROTATION_DELETE_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.context = context
        self.has_multiple_teams = has_multiple_teams
        self.is_ephemeral = is_ephemeral
        self.interaction = interaction
        self.on_confirmed = on_confirmed
        self.on_unavailable = on_unavailable
        self.dispatcher = dispatcher
        self._init_guard_state()

        self.confirm_button = _ConfirmUnassignSlotButton()
        self.cancel_button = _CancelUnassignSlotButton()
        self.container: discord.ui.Container
        self.render_prompt_layout()

    def _mount_text_layout(self, *, content: str) -> None:
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(content),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(self.confirm_button, self.cancel_button),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def _finish_with_content(self, *, content: str) -> None:
        self._mark_resolved()
        self.disable_all()
        self.stop()
        self._mount_text_layout(content=content)

    def _finish_with_status(self, *, title: str, body: str) -> None:
        self._finish_with_content(content=f"## {title}\n{body}")

    def _slot_label(self) -> str:
        escaped_slot = escape_discord_text(text=self.context.slot.name, escape_brackets=True)
        escaped_team = escape_discord_text(text=self.context.team.name, escape_brackets=True)
        return f"slot **{escaped_slot}** in team **{escaped_team}**"

    async def _handle_unassign_error(
        self,
        *,
        interaction: discord.Interaction,
        error: RotationV2ServiceError,
    ) -> None:
        # Close with a terminal unavailable card when the target entity disappeared concurrently.
        if error.code is RotationV2ErrorCode.ROTATION_NOT_FOUND:
            self._finish_with_status(title="Slot Unavailable", body=ROTATION_NO_LONGER_EXISTS_ERROR)
            await safe_edit_view_from_interaction(
                interaction=interaction,
                view=self,
                context_label="slot unassign confirmation",
            )
            await invoke_optional_interaction_callback(
                callback=self.on_unavailable,
                interaction=interaction,
                label="slot unassign unavailable",
            )
            return
        if error.code is RotationV2ErrorCode.TEAM_NOT_FOUND:
            escaped_team = escape_discord_text(text=self.context.team.name, escape_brackets=True)
            self._finish_with_status(
                title="Slot Unavailable",
                body=f"Team **{escaped_team}** no longer exists in this rotation.",
            )
            await safe_edit_view_from_interaction(
                interaction=interaction,
                view=self,
                context_label="slot unassign confirmation",
            )
            await invoke_optional_interaction_callback(
                callback=self.on_unavailable,
                interaction=interaction,
                label="slot unassign unavailable",
            )
            return
        if error.code is RotationV2ErrorCode.SLOT_NOT_FOUND:
            self._finish_with_status(
                title="Slot Unavailable",
                body=f"The {self._slot_label()} no longer exists in this rotation.",
            )
            await safe_edit_view_from_interaction(
                interaction=interaction,
                view=self,
                context_label="slot unassign confirmation",
            )
            await invoke_optional_interaction_callback(
                callback=self.on_unavailable,
                interaction=interaction,
                label="slot unassign unavailable",
            )
            return

        formatted = format_rotation_v2_error_message(error=error)
        if error.code in (
            RotationV2ErrorCode.ROTATION_NOT_RUNNING,
            RotationV2ErrorCode.SLOT_ALREADY_OPEN,
            RotationV2ErrorCode.WHEN_OUTSIDE_HORIZON,
        ):
            self._finish_with_status(title="Cannot Unassign", body=formatted)
            await safe_edit_view_from_interaction(
                interaction=interaction,
                view=self,
                context_label="slot unassign confirmation",
            )
            return
        if error.code is RotationV2ErrorCode.PERMISSION_DENIED:
            self._finish_with_status(title="Permission Denied", body=formatted)
            await safe_edit_view_from_interaction(
                interaction=interaction,
                view=self,
                context_label="slot unassign confirmation",
            )
            await send_ephemeral_notice(interaction=interaction, message=formatted)
            return

        # Keep controls active for recoverable errors.
        await send_ephemeral_notice(interaction=interaction, message=formatted)

    async def _apply_timeout(self) -> None:
        if self._resolved:
            return
        self._mark_resolved()
        self.disable_all()
        self._mount_text_layout(content=f"## Unassign Timed Out\nNo changes were made to {self._slot_label()}.")
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="slot unassign confirmation",
        )

    def render_prompt_layout(self) -> None:
        """Builds and mounts the confirmation card warning about fill pings and affected shifts."""
        self._mount_text_layout(
            content=format_rotation_slot_unassign_confirm_card(
                context=self.context,
                has_multiple_teams=self.has_multiple_teams,
            )
        )

    def disable_all(self) -> None:
        """Disables both confirmation buttons."""
        self.confirm_button.disabled = True
        self.cancel_button.disabled = True

    async def confirm_unassign(self, *, interaction: discord.Interaction) -> None:
        """Executes the confirmed unassign override and updates the prompt with the summary."""
        if self._resolved or self._is_busy:
            return

        self._is_busy = True
        try:
            ctx = self.sync_guild_context(interaction=interaction)
            try:
                actor = await resolve_rotation_actor(server_id=ctx.guild_id, user=interaction.user)
                result = await unassign_slot(
                    server_id=ctx.guild_id,
                    actor=actor,
                    rotation=RotationRef.by_id(self.context.rotation.id),
                    slot=SlotRef.by_id(self.context.slot.id),
                    start_utc=self.context.start_utc,
                    block_count=self.context.explicit_block_count,
                    now_utc=ctx.curr_time,
                    membership=build_interaction_membership_snapshot(
                        guild=ctx.guild,
                        server_id=ctx.guild_id,
                        user=interaction.user,
                    ),
                    dispatcher=resolve_rotation_v2_dispatcher(dispatcher=self.dispatcher),
                )
            except RotationV2ServiceError as err:
                await self._handle_unassign_error(interaction=interaction, error=err)
                return
            except Exception as err:
                logger.exception(
                    "Failed to unassign slot %s in rotation %s (server %s)",
                    self.context.slot.id,
                    self.context.rotation.id,
                    ctx.guild_id,
                )
                await send_ephemeral_notice(
                    interaction=interaction,
                    message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
                )
                return

            unassigned_card = format_rotation_slot_unassigned_card(
                result=result,
                has_multiple_teams=self.has_multiple_teams,
            )
            self._finish_with_content(content=unassigned_card)
            await edit_view_or_send_fallback_confirmation(
                interaction=interaction,
                view=self,
                context_label="slot unassign confirmation",
                confirmation=unassigned_card,
            )
            await invoke_optional_view_callback(
                callback=self.on_confirmed,
                interaction=interaction,
                result=result,
                label="slot unassign confirmed",
            )
        finally:
            await self._finish_busy_guard()

    async def cancel_unassign(self, *, interaction: discord.Interaction) -> None:
        """Cancels the unassign confirmation and disables controls."""
        if self._resolved or self._is_busy:
            if interaction.response.is_done() is not True:
                await interaction.response.defer()
            return

        self._finish_with_status(
            title="Unassign Cancelled",
            body=f"No changes were made to {self._slot_label()}.",
        )
        await edit_view_from_interaction(interaction=interaction, view=self)
