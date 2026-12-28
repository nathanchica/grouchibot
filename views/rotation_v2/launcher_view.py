"""Ephemeral launcher view opening the pre-populated rotation v2 `EditRotationModal`."""

from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from functools import partial
from typing import Self
from uuid import UUID

import discord

from data.rotation_v2.types import RotationRecord
from services.party.types import PartyRoleWarningCode
from services.rotation_v2.effects import RotationEffectDispatcher
from services.rotation_v2.rotations import EditRotationResult, RotationEditContext
from utils.interactions import (
    DeferredNoticeMode,
    get_interaction_deferred_mode,
    send_deferred_ephemeral_notice,
)
from utils.text import escape_discord_text
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    ViewContext,
    ViewContextMixin,
    authorize_caller_interaction,
    edit_view_from_interaction,
    safe_edit_layout_view,
)
from views.rotation_v2.common import (
    GuardedRotationViewMixin,
    edit_view_or_send_fallback_confirmation,
    invoke_optional_view_callback,
    safe_edit_view_from_interaction,
)
from views.rotation_v2.formatting.common import (
    ROTATION_NO_LONGER_EXISTS_ERROR,
    ROTATION_VIEW_TIMEOUT_SECONDS,
)
from views.rotation_v2.formatting.notices import format_rotation_edited_message
from views.rotation_v2.modals import EditRotationModal


class _OpenEditRotationModalButton(discord.ui.Button["RotationEditLauncherView"]):
    def __init__(self) -> None:
        super().__init__(label="Edit Rotation", style=discord.ButtonStyle.primary)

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

        if view._resolved or view._is_busy or view.is_finished():
            if interaction.response.is_done() is not True:
                await interaction.response.defer()
            return

        # Track each opened modal by token so an earlier form cannot commit after a newer one opens.
        view._active_modal_token += 1
        modal_token = view._active_modal_token
        # Reset captured role warnings before opening a fresh modal attempt.
        view._last_role_warnings = ()

        async def _sync_and_capture(
            modal_interaction: discord.Interaction,
            result: EditRotationResult,
        ) -> Sequence[PartyRoleWarningCode]:
            if view.on_edited_role_sync is None:
                return ()
            warnings = tuple(await view.on_edited_role_sync(modal_interaction, result))
            view._last_role_warnings = warnings
            return warnings

        modal = EditRotationModal(
            rotation=view.rotation,
            author_id=view.author_id,
            on_edited_role_sync=_sync_and_capture if view.on_edited_role_sync is not None else None,
            on_success=view.handle_edit_submitted,
            on_rotation_deleted=view.handle_rotation_missing,
            response_mode="update_message",
            submission_guard=partial(view.hold_modal_submission, modal_token=modal_token),
            dispatcher=view.dispatcher,
        )
        await interaction.response.send_modal(modal)


class _CancelEditRotationLauncherButton(discord.ui.Button["RotationEditLauncherView"]):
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

        await view.cancel_edit(interaction=interaction)


class RotationEditLauncherView(GuardedRotationViewMixin, ViewContextMixin, discord.ui.LayoutView):
    """Caller-only ephemeral launcher card that opens the pre-filled `EditRotationModal`."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        rotation: RotationRecord,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        on_edited_role_sync: (
            Callable[[discord.Interaction, EditRotationResult], Awaitable[Sequence[PartyRoleWarningCode]]] | None
        ) = None,
        on_edit_submitted: Callable[[discord.Interaction, EditRotationResult], Awaitable[None]] | None = None,
        dispatcher: RotationEffectDispatcher | None = None,
        timeout: float = ROTATION_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.rotation = rotation
        self.rotation_id: UUID = rotation.id
        self.is_ephemeral = is_ephemeral
        self.interaction = interaction
        self.on_edited_role_sync = on_edited_role_sync
        self.on_edit_submitted = on_edit_submitted
        self.dispatcher = dispatcher
        self._init_guard_state()
        self._active_modal_token: int = 0
        self._cancelled: bool = False
        self._completed: bool = False
        self._last_role_warnings: tuple[PartyRoleWarningCode, ...] = ()

        self.edit_button = _OpenEditRotationModalButton()
        self.cancel_button = _CancelEditRotationLauncherButton()
        self.container: discord.ui.Container
        self.render_launcher_layout()

    @classmethod
    def from_context(
        cls,
        *,
        view_ctx: ViewContext,
        context: RotationEditContext,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        on_edited_role_sync: (
            Callable[[discord.Interaction, EditRotationResult], Awaitable[Sequence[PartyRoleWarningCode]]] | None
        ) = None,
        on_edit_submitted: Callable[[discord.Interaction, EditRotationResult], Awaitable[None]] | None = None,
        dispatcher: RotationEffectDispatcher | None = None,
        timeout: float = ROTATION_VIEW_TIMEOUT_SECONDS,
    ) -> Self:
        """Builds a `RotationEditLauncherView` directly from `prepare_rotation_edit` output."""
        return cls(
            view_ctx=view_ctx,
            rotation=context.rotation,
            is_ephemeral=is_ephemeral,
            interaction=interaction,
            on_edited_role_sync=on_edited_role_sync,
            on_edit_submitted=on_edit_submitted,
            dispatcher=dispatcher,
            timeout=timeout,
        )

    async def _safe_edit_view(self) -> None:
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="rotation edit launcher",
        )

    async def _apply_timeout(self) -> None:
        if self._resolved:
            return
        self._mark_resolved()
        self.disable_all()
        self.render_status_layout(
            title="Launcher Timed Out",
            body="This rotation edit prompt timed out. Run `/rotation edit` again to continue.",
        )
        await self._safe_edit_view()

    def render_launcher_layout(self) -> None:
        """Builds and mounts the initial edit-launcher card."""
        escaped_alias = escape_discord_text(text=self.rotation.alias, escape_brackets=True)
        escaped_name = escape_discord_text(text=self.rotation.name, escape_brackets=True)
        prompt = (
            f"## [{escaped_alias}] Edit {escaped_name}\n"
            "Click **Edit Rotation** below to update this rotation's settings."
        )
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(prompt),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(self.edit_button, self.cancel_button),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def render_status_layout(self, *, title: str, body: str) -> None:
        """Replaces the launcher body with a terminal status notice and disabled controls."""
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(f"## {title}\n{body}"),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(self.edit_button, self.cancel_button),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    @asynccontextmanager
    async def hold_modal_submission(self, *, modal_token: int) -> AsyncIterator[str | None]:
        """Guards modal submission so cancelled, completed, busy, or superseded forms cannot commit edits."""
        if self._cancelled:
            yield "This rotation edit prompt was already cancelled. Run `/rotation edit` again to make changes."
            return
        if self._completed:
            yield (
                "This rotation edit prompt has already been completed. Run `/rotation edit` again to make more changes."
            )
            return
        if self._is_busy:
            yield "Another rotation edit submission is already in progress."
            return
        if modal_token != self._active_modal_token:
            yield "This edit form is outdated because a newer edit form was opened."
            return

        # Hold the busy guard across the DB edit and launcher update so Cancel or timeout cannot interleave.
        self._is_busy = True
        self._last_role_warnings = ()
        try:
            yield None
        finally:
            await self._finish_busy_guard()

    async def cancel_edit(self, *, interaction: discord.Interaction) -> None:
        """Cancels the edit launcher if not already resolved."""
        if self._resolved or self._is_busy or self.is_finished():
            if interaction.response.is_done() is not True:
                await interaction.response.defer()
            return
        self._cancelled = True
        self._mark_resolved()
        self.disable_all()
        self.stop()
        self.render_status_layout(
            title="Edit Cancelled",
            body="No changes were made to the rotation.",
        )
        await edit_view_from_interaction(interaction=interaction, view=self)

    async def handle_edit_submitted(
        self,
        interaction: discord.Interaction,
        result: EditRotationResult,
    ) -> None:
        """Updates the launcher after a successful edit and forwards to any optional callback."""
        if self._cancelled or self._completed:
            return
        # Always apply the committed edit result even if the launcher timed out while the modal was open.
        self._completed = True
        self._mark_resolved()
        self.rotation = result.rotation
        role_warnings = self._last_role_warnings
        self._last_role_warnings = ()
        confirmation = format_rotation_edited_message(result=result, role_warnings=role_warnings)
        self.disable_all()
        self.stop()
        self.render_status_layout(
            title="Rotation Updated",
            body=confirmation,
        )
        await edit_view_or_send_fallback_confirmation(
            interaction=interaction,
            view=self,
            context_label="rotation edit launcher",
            confirmation=confirmation,
            changed=result.changed,
        )
        await invoke_optional_view_callback(
            callback=self.on_edit_submitted,
            interaction=interaction,
            result=result,
            label="rotation edit submitted",
        )

    async def handle_rotation_missing(
        self,
        interaction: discord.Interaction,
        *,
        deferred_mode: DeferredNoticeMode = DeferredNoticeMode.NONE,
    ) -> None:
        """Handles the case where the target rotation was deleted before modal submission."""
        self._capture_message(interaction=interaction)
        effective_mode = (
            deferred_mode
            if deferred_mode is not DeferredNoticeMode.NONE
            else get_interaction_deferred_mode(interaction=interaction)
        )
        if self._cancelled or self._completed:
            return
        self._completed = True
        self._mark_resolved()
        self.disable_all()
        self.stop()
        self.render_status_layout(
            title="Rotation Unavailable",
            body=ROTATION_NO_LONGER_EXISTS_ERROR,
        )
        await send_deferred_ephemeral_notice(
            interaction=interaction,
            message=ROTATION_NO_LONGER_EXISTS_ERROR,
            deferred_mode=effective_mode,
        )
        # Prefer editing via the active interaction when deferred for MESSAGE_UPDATE so
        # ephemeral launchers with self.interaction=None or a stale token still disable controls.
        is_done = getattr(interaction.response, "is_done", None)
        if effective_mode is DeferredNoticeMode.MESSAGE_UPDATE and callable(is_done) and is_done() is True:
            await safe_edit_view_from_interaction(
                interaction=interaction,
                view=self,
                context_label="rotation edit launcher",
            )
            return
        await self._safe_edit_view()

    def disable_all(self) -> None:
        """Disables both launcher buttons."""
        self.edit_button.disabled = True
        self.cancel_button.disabled = True
