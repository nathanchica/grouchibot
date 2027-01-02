import logging
from collections.abc import Awaitable, Callable

import discord

from domain.user_settings.errors import UserSettingsError
from domain.user_settings.models import TimezoneClearImpact
from services.user_settings.actions import clear_user_timezone
from services.user_settings.types import UpdateTimezoneResult
from utils.constants import GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from views.components import edit_view_from_interaction, safe_edit_layout_view
from views.context import ViewContext, ViewContextMixin
from views.formatting import sanitize_db_error_message
from views.interaction_auth import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    authorize_caller_interaction,
    defer_and_authorize_caller_interaction,
)
from views.user_settings.formatting import (
    TIMEZONE_CLEAR_TIMEOUT_SECONDS,
    format_timezone_clear_confirm_prompt,
    format_timezone_updated_message,
    format_user_settings_error_message,
)

logger = logging.getLogger(__name__)


class _ConfirmClearTimezoneButton(discord.ui.Button["TimezoneClearConfirmView"]):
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
            result = await clear_user_timezone(
                user=interaction.user,
                ctx=ctx,
            )
        except UserSettingsError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_user_settings_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to clear user timezone in server %s", ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        view.disable_all()
        view.stop()
        view.render_status_layout(
            title="Timezone Cleared" if result.changed else "Timezone Already Unset",
            body=format_timezone_updated_message(result=result),
        )
        await edit_view_from_interaction(interaction=interaction, view=view)
        if view.on_confirmed is not None:
            await view.on_confirmed(interaction, result)


class _CancelClearTimezoneButton(discord.ui.Button["TimezoneClearConfirmView"]):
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
            body="Your timezone and saved availability were not changed.",
        )
        await edit_view_from_interaction(interaction=interaction, view=view)


class TimezoneClearConfirmView(ViewContextMixin, discord.ui.LayoutView):
    """Caller-only confirmation card warning that clearing timezone deletes saved availability."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        impact: TimezoneClearImpact,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        on_confirmed: Callable[[discord.Interaction, UpdateTimezoneResult], Awaitable[None]] | None = None,
        timeout: float = TIMEZONE_CLEAR_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.impact = impact
        self.is_ephemeral = is_ephemeral
        self.interaction = interaction
        self.on_confirmed = on_confirmed
        self.message: discord.Message | None = None

        self.confirm_button = _ConfirmClearTimezoneButton()
        self.cancel_button = _CancelClearTimezoneButton()
        self.container: discord.ui.Container
        self.render_prompt_layout()

    def render_prompt_layout(self) -> None:
        prompt = format_timezone_clear_confirm_prompt(impact=self.impact)
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(f"## Clear Timezone?\n{prompt}"),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(self.confirm_button, self.cancel_button),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def render_status_layout(self, *, title: str | None = None, body: str) -> None:
        text = f"## {title}\n{body}" if title else body
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(text),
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
            body="Clear confirmation timed out. Your timezone and saved availability weren't changed.",
        )
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="timezone clear confirmation",
        )
