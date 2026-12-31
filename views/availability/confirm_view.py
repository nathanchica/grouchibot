import logging
from collections.abc import Awaitable, Callable

import discord

from services.availability.actions import (
    save_prepared_special_availability,
    save_prepared_weekly_availability,
)
from services.availability.errors import AvailabilityError, AvailabilityErrorCode
from services.availability.types import (
    PreparedAvailabilityEdit,
    PreparedWeeklyAvailability,
    SaveAvailabilityResult,
)
from utils.constants import GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from views.availability.formatting import (
    AVAILABILITY_CONFIRM_TIMEOUT_SECONDS,
    format_availability_display_update_failed_message,
    format_availability_edit_cancelled_message,
    format_availability_edit_confirm_header,
    format_availability_edit_confirm_prompt,
    format_availability_edit_confirmed_message,
    format_availability_edit_preview_body,
    format_availability_edit_timeout_message,
    format_availability_error_message,
)
from views.components import edit_view_from_interaction, safe_edit_layout_view
from views.context import ViewContext, ViewContextMixin
from views.formatting import sanitize_db_error_message
from views.interaction_auth import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    authorize_caller_interaction,
    defer_and_authorize_caller_interaction,
)

logger = logging.getLogger(__name__)

_TERMINAL_CONFIRM_ERRORS: frozenset[AvailabilityErrorCode] = frozenset(
    {
        AvailabilityErrorCode.TIMEZONE_REQUIRED,
        AvailabilityErrorCode.OVERRIDE_CAPACITY_REACHED,
        AvailabilityErrorCode.INVALID_SCHEDULE,
    }
)


class _ConfirmEditButton(discord.ui.Button["AvailabilityEditConfirmView"]):
    def __init__(self) -> None:
        super().__init__(label="Confirm", style=discord.ButtonStyle.success)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        if not view.is_ephemeral and view.message is None and interaction.message is not None:
            view.message = interaction.message

        if not await defer_and_authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        if view._resolved or view._is_busy:
            if interaction.response.is_done() is not True:
                await interaction.response.defer()
            return

        view._is_busy = True
        try:
            ctx = view.sync_guild_context(interaction=interaction)
            try:
                if isinstance(view.prepared, PreparedWeeklyAvailability):
                    result = await save_prepared_weekly_availability(
                        user=interaction.user,
                        prepared=view.prepared,
                        ctx=ctx,
                    )
                else:
                    result = await save_prepared_special_availability(
                        user=interaction.user,
                        prepared=view.prepared,
                        ctx=ctx,
                    )
            except AvailabilityError as err:
                if err.code in _TERMINAL_CONFIRM_ERRORS:
                    view._resolved = True
                    view._timeout_pending = False
                    view.disable_all()
                    view.stop()
                    view.render_layout(status_message=format_availability_error_message(error=err))
                    await edit_view_from_interaction(interaction=interaction, view=view)
                    return
                await send_ephemeral_notice(
                    interaction=interaction,
                    message=format_availability_error_message(error=err),
                )
                return
            except Exception as err:
                logger.exception(
                    "Failed to save availability edit for user %s in server %s",
                    interaction.user.id,
                    ctx.guild_id,
                )
                await send_ephemeral_notice(
                    interaction=interaction,
                    message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
                )
                return

            status_message = format_availability_edit_confirmed_message(
                prepared=view.prepared,
                result=result,
            )
            view.saved_result = result
            view._resolved = True
            view._timeout_pending = False
            view.disable_all()
            view.stop()
            view.render_layout(status_message=status_message)
            await edit_view_from_interaction(interaction=interaction, view=view)

            if view.on_confirmed is not None:
                try:
                    await view.on_confirmed(interaction, result)
                except Exception:
                    logger.exception(
                        "Post-commit callback failed for availability edit confirmation in server %s",
                        ctx.guild_id,
                    )
                    await send_ephemeral_notice(
                        interaction=interaction,
                        message=format_availability_display_update_failed_message(
                            confirmation=status_message,
                            changed=result.changed,
                        ),
                    )
        finally:
            view._is_busy = False
            if view._timeout_pending and not view._resolved:
                await view._apply_timeout()


class _CancelEditButton(discord.ui.Button["AvailabilityEditConfirmView"]):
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
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        if view._resolved or view._is_busy:
            if interaction.response.is_done() is not True:
                await interaction.response.defer()
            return

        view._resolved = True
        view._timeout_pending = False
        view.disable_all()
        view.stop()
        view.render_layout(status_message=format_availability_edit_cancelled_message(prepared=view.prepared))
        await edit_view_from_interaction(interaction=interaction, view=view)


class AvailabilityEditConfirmView(ViewContextMixin, discord.ui.LayoutView):
    """Caller-only Components V2 confirmation card for replacing weekly or special availability."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        prepared: PreparedAvailabilityEdit,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        on_confirmed: Callable[[discord.Interaction, SaveAvailabilityResult], Awaitable[None]] | None = None,
        timeout: float = AVAILABILITY_CONFIRM_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.prepared = prepared
        self.is_ephemeral = is_ephemeral
        self.interaction: discord.Interaction | None = interaction
        self.on_confirmed = on_confirmed
        self.message: discord.Message | None = None
        self.saved_result: SaveAvailabilityResult | None = None
        self._is_busy = False
        self._resolved = False
        self._timeout_pending = False

        self.confirm_button = _ConfirmEditButton()
        self.cancel_button = _CancelEditButton()
        self.container: discord.ui.Container
        self.render_layout(status_message=format_availability_edit_confirm_prompt(prepared=self.prepared))

    def render_layout(self, *, status_message: str) -> None:
        """Builds or updates the confirmation card container with the new-hours preview and status text."""
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(format_availability_edit_confirm_header(prepared=self.prepared)),
            discord.ui.TextDisplay(format_availability_edit_preview_body(prepared=self.prepared)),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay(status_message),
            discord.ui.ActionRow(self.confirm_button, self.cancel_button),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def disable_all(self) -> None:
        """Disables both confirmation buttons."""
        self.confirm_button.disabled = True
        self.cancel_button.disabled = True

    async def _apply_timeout(self) -> None:
        """Finalizes a pending or active timeout by disabling controls and updating the card."""
        if self._resolved:
            return
        self._resolved = True
        self._timeout_pending = False
        self.disable_all()
        self.render_layout(status_message=format_availability_edit_timeout_message(prepared=self.prepared))
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="availability edit confirmation",
        )

    async def on_timeout(self) -> None:
        """Disables controls and updates the confirmation card when the prompt times out."""
        if self._resolved:
            return
        if self._is_busy:
            self._timeout_pending = True
            return
        await self._apply_timeout()
