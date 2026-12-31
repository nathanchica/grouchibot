import logging
from collections.abc import Awaitable, Callable

import discord

from services.availability.actions import clear_user_availability
from services.availability.errors import AvailabilityError
from services.availability.types import AvailabilityClearScope, ClearUserAvailabilityResult, UserAvailabilityState
from utils.constants import GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from views.availability.formatting import (
    AVAILABILITY_CONFIRM_TIMEOUT_SECONDS,
    format_availability_clear_prompt,
    format_availability_cleared_message,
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


class _ConfirmClearButton(discord.ui.Button["AvailabilityClearConfirmView"]):
    def __init__(self) -> None:
        super().__init__(label="Confirm Clear", style=discord.ButtonStyle.danger)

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

        ctx = view.sync_guild_context(interaction=interaction)
        try:
            result = await clear_user_availability(
                user=interaction.user,
                scope=view.scope,
                ctx=ctx,
            )
        except AvailabilityError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_availability_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to clear availability (%s) in server %s", view.scope.value, ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        view.disable_all()
        view.stop()
        view.render_status_layout(
            title="Availability Cleared" if result.cleared_anything else "Nothing to Clear",
            body=format_availability_cleared_message(result=result),
        )
        await edit_view_from_interaction(interaction=interaction, view=view)
        if view.on_confirmed is not None:
            await view.on_confirmed(interaction, result)


class _CancelClearButton(discord.ui.Button["AvailabilityClearConfirmView"]):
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

        view.disable_all()
        view.stop()
        view.render_status_layout(
            title="Clear Cancelled",
            body="No changes were made to your saved availability.",
        )
        await edit_view_from_interaction(interaction=interaction, view=view)


class AvailabilityClearConfirmView(ViewContextMixin, discord.ui.LayoutView):
    """Caller-only confirmation card with Confirm Clear and Cancel controls."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        scope: AvailabilityClearScope,
        state: UserAvailabilityState,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        on_confirmed: Callable[[discord.Interaction, ClearUserAvailabilityResult], Awaitable[None]] | None = None,
        timeout: float = AVAILABILITY_CONFIRM_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.scope = scope
        self.state = state
        self.is_ephemeral = is_ephemeral
        self.interaction = interaction
        self.on_confirmed = on_confirmed
        self.message: discord.Message | None = None

        self.confirm_button = _ConfirmClearButton()
        self.cancel_button = _CancelClearButton()
        self.container: discord.ui.Container
        self.render_prompt_layout()

    def render_prompt_layout(self) -> None:
        title, prompt = format_availability_clear_prompt(scope=self.scope, state=self.state)
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(f"## {title}\n{prompt}"),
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
        self.render_status_layout(
            title="Clear Timed Out",
            body="No changes were made to your saved availability.",
        )
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="availability clear confirmation",
        )
