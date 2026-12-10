import logging

import discord

from services.availability.actions import update_special_override_modes
from services.availability.errors import AvailabilityError, AvailabilityErrorCode
from services.availability.types import (
    AvailabilityOverrideMode,
    UpdateSpecialOverrideModesResult,
    UpsertSpecialAvailabilityResult,
)
from utils.constants import GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from views.availability.formatting import (
    AVAILABILITY_VIEW_TIMEOUT_SECONDS,
    format_availability_error_message,
    format_special_feedback_body,
    format_special_feedback_header,
)
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    ViewContext,
    ViewContextMixin,
    authorize_caller_interaction,
    edit_view_from_interaction,
    safe_edit_layout_view,
    sanitize_db_error_message,
)

logger = logging.getLogger(__name__)

_TERMINAL_TOGGLE_ERRORS: frozenset[AvailabilityErrorCode] = frozenset(
    {
        AvailabilityErrorCode.OVERRIDE_NOT_FOUND,
        AvailabilityErrorCode.TIMEZONE_REQUIRED,
        AvailabilityErrorCode.CANNOT_SWITCH_DAY_OFF_TO_ADD,
    }
)


def _toggle_button_config(
    *,
    result: UpsertSpecialAvailabilityResult | UpdateSpecialOverrideModesResult,
) -> tuple[str, discord.ButtonStyle]:
    target_mode = result.suggested_toggle_mode
    if target_mode == AvailabilityOverrideMode.REPLACE:
        style = discord.ButtonStyle.primary if result.has_redundant_add else discord.ButtonStyle.secondary
        return ("Switch to Replace", style)
    return ("Switch to Add", discord.ButtonStyle.secondary)


class _ToggleOverrideModeButton(discord.ui.Button["SpecialOverrideFeedbackView"]):
    def __init__(
        self,
        *,
        result: UpsertSpecialAvailabilityResult | UpdateSpecialOverrideModesResult,
    ) -> None:
        label, style = _toggle_button_config(result=result)
        super().__init__(label=label, style=style)

    def sync_from_result(
        self,
        *,
        result: UpsertSpecialAvailabilityResult | UpdateSpecialOverrideModesResult,
        disabled: bool,
    ) -> None:
        label, style = _toggle_button_config(result=result)
        self.label = label
        self.style = style
        self.disabled = disabled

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

        target_mode = view.result.suggested_toggle_mode
        override_dates = tuple(override.override_date for override in view.result.toggleable_overrides)
        if target_mode is None or not override_dates:
            view.disable_all()
            view.stop()
            view.render_layout()
            await edit_view_from_interaction(interaction=interaction, view=view)
            return

        ctx = view.sync_guild_context(interaction=interaction)
        try:
            updated = await update_special_override_modes(
                user=interaction.user,
                override_dates=override_dates,
                target_mode=target_mode,
                ctx=ctx,
            )
        except AvailabilityError as err:
            if err.code in _TERMINAL_TOGGLE_ERRORS:
                view.disable_all()
                view.stop()
                view.render_layout(note=format_availability_error_message(error=err))
                await edit_view_from_interaction(interaction=interaction, view=view)
                return
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_availability_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to toggle special override mode in server %s", ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        view.result = updated
        if updated.suggested_toggle_mode is None:
            view.disable_all()
            view.stop()
        else:
            self.sync_from_result(result=updated, disabled=view.is_disabled)
        view.render_layout()
        await edit_view_from_interaction(interaction=interaction, view=view)


class SpecialOverrideFeedbackView(ViewContextMixin, discord.ui.LayoutView):
    """Ephemeral special-hours confirmation card with an inline Add/Replace toggle button."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        result: UpsertSpecialAvailabilityResult | UpdateSpecialOverrideModesResult,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        timeout: float = AVAILABILITY_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        resolved_timeout = None if result.suggested_toggle_mode is None else timeout
        super().__init__(timeout=resolved_timeout)
        self.view_ctx = view_ctx
        self.result: UpsertSpecialAvailabilityResult | UpdateSpecialOverrideModesResult = result
        self.is_ephemeral = is_ephemeral
        self.interaction = interaction
        self.message: discord.Message | None = None
        self._disabled = False

        self.toggle_button: _ToggleOverrideModeButton | None = (
            _ToggleOverrideModeButton(result=result) if result.suggested_toggle_mode is not None else None
        )
        self.container: discord.ui.Container
        self.render_layout()

    @property
    def is_disabled(self) -> bool:
        """Returns True once the toggle action has been permanently disabled."""
        return self._disabled

    def render_layout(self, *, note: str | None = None) -> None:
        header = format_special_feedback_header(result=self.result)
        if note:
            header = f"{header}\n{note}"
        body = format_special_feedback_body(result=self.result)
        items: list[discord.ui.Item] = [
            discord.ui.TextDisplay(header),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay(body),
        ]
        if self.toggle_button is not None and (self.result.suggested_toggle_mode is not None or self._disabled):
            self.toggle_button.sync_from_result(result=self.result, disabled=self._disabled)
            items.extend(
                [
                    discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
                    discord.ui.ActionRow(self.toggle_button),
                ]
            )

        self.container = discord.ui.Container(
            *items,
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def disable_all(self) -> None:
        self._disabled = True
        if self.toggle_button is not None:
            self.toggle_button.disabled = True

    async def on_timeout(self) -> None:
        self.disable_all()
        self.render_layout()
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="special override feedback",
        )
