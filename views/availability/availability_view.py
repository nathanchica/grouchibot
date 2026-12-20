import logging

import discord

from services.availability.actions import load_availability_view, load_user_availability
from services.availability.errors import AvailabilityError
from services.availability.types import (
    DEFAULT_EFFECTIVE_VIEW_DAYS,
    AvailabilityClearScope,
    ClearUserAvailabilityResult,
    EffectiveAvailabilityView,
    SaveAvailabilityResult,
)
from utils.constants import GENERIC_ERROR
from utils.interactions import (
    DeferredNoticeMode,
    edit_ephemeral_deferred_error,
    edit_original_view,
    send_ephemeral_notice,
)
from views.availability.clear_view import AvailabilityClearConfirmView
from views.availability.formatting import (
    AVAILABILITY_VIEW_TIMEOUT_SECONDS,
    format_availability_cleared_message,
    format_availability_error_message,
    format_availability_not_set_message,
    format_availability_nothing_to_clear_message,
    format_availability_paused_message,
    format_availability_view_empty_body,
    format_availability_view_footer,
    format_availability_view_header,
    format_effective_availability_days,
    format_further_special_days,
)
from views.availability.launcher_view import AvailabilityEditLauncherView
from views.availability.modals import AvailabilityModalKind, build_availability_modal
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    ViewContext,
    ViewContextMixin,
    authorize_caller_interaction,
    defer_and_authorize_caller_interaction,
    defer_and_authorize_guild_user_interaction,
    safe_edit_layout_view,
    sanitize_db_error_message,
)

logger = logging.getLogger(__name__)


def _extract_user_display_name(*, user: object | None) -> str | None:
    raw_name = getattr(user, "display_name", None) if user is not None else None
    if isinstance(raw_name, str) and raw_name.strip():
        return raw_name.strip()
    return None


async def _open_self_edit_modal(
    *,
    view: "AvailabilityView",
    interaction: discord.Interaction,
    kind: AvailabilityModalKind,
) -> None:
    # Fast path: use preloaded owner_state so opening the modal does zero DB calls.
    state = view.effective_view.owner_state
    if state is not None:
        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        if state.timezone_info is None:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_availability_error_message(
                    error=AvailabilityError.timezone_required(user_id=view.author_id)
                ),
            )
            return

        modal = build_availability_modal(
            kind=kind,
            state=state,
            author_id=view.author_id,
            embed_color=view.embed_color,
            on_success=view.handle_schedule_saved,
        )
        await interaction.response.send_modal(modal)
        return

    # Fallback path: defer ephemerally before reading availability state and show a launcher card.
    view._capture_message(interaction=interaction)
    if not await defer_and_authorize_caller_interaction(
        interaction=interaction,
        author_id=view.author_id,
        caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
    ):
        return

    try:
        state = await load_user_availability(user=interaction.user, use_cache=True)
    except AvailabilityError as err:
        await edit_ephemeral_deferred_error(
            interaction=interaction,
            message=format_availability_error_message(error=err),
        )
        return
    except Exception as err:
        logger.exception(
            "Failed to load user availability for modal edit in server %s",
            getattr(view.guild, "id", None),
        )
        await edit_ephemeral_deferred_error(
            interaction=interaction,
            message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
        )
        return

    if state.timezone_info is None:
        await edit_ephemeral_deferred_error(
            interaction=interaction,
            message=format_availability_error_message(
                error=AvailabilityError.timezone_required(user_id=view.author_id)
            ),
        )
        return

    launcher_view = AvailabilityEditLauncherView(
        view_ctx=view.view_ctx,
        kind=kind,
        state=state,
        is_ephemeral=True,
        interaction=interaction,
        on_saved=view.handle_schedule_saved,
    )
    await edit_original_view(interaction=interaction, view=launcher_view)


class _ViewInMyTimezoneButton(discord.ui.Button["AvailabilityView"]):
    def __init__(self) -> None:
        super().__init__(label="View in My Timezone", style=discord.ButtonStyle.primary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        if not await defer_and_authorize_guild_user_interaction(
            interaction=interaction,
            deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
        ):
            return
        try:
            localized = await load_availability_view(
                target_user=view.target_user_id,
                viewer_user=interaction.user,
                force_utc=False,
                days=view.days,
                use_cache=True,
            )
        except AvailabilityError as err:
            await edit_ephemeral_deferred_error(
                interaction=interaction,
                message=format_availability_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception(
                "Failed to load localized availability for target %s in server %s",
                view.target_user_id,
                getattr(interaction.guild, "id", None),
            )
            await edit_ephemeral_deferred_error(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        if localized.target_is_paused:
            await interaction.edit_original_response(
                content=format_availability_paused_message(
                    target_user_id=localized.target_user_id,
                    is_self=localized.is_self,
                    is_ephemeral=True,
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        if not localized.target_has_availability:
            await interaction.edit_original_response(
                content=format_availability_not_set_message(target_user_id=localized.target_user_id),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        localized_view = AvailabilityView(
            view_ctx=ViewContext.from_interaction(interaction=interaction, embed_color=view.embed_color),
            effective_view=localized,
            target_display_name=view.target_display_name,
            days=view.days,
            is_ephemeral=True,
            show_edit_controls=False,
            show_timezone_button=False,
        )
        await edit_original_view(interaction=interaction, view=localized_view)


class _EditWeeklyButton(discord.ui.Button["AvailabilityView"]):
    def __init__(self) -> None:
        super().__init__(label="Edit Weekly", style=discord.ButtonStyle.primary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        await _open_self_edit_modal(view=view, interaction=interaction, kind="weekly")


class _EditSpecialButton(discord.ui.Button["AvailabilityView"]):
    def __init__(self) -> None:
        super().__init__(label="Edit Special", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        await _open_self_edit_modal(view=view, interaction=interaction, kind="special")


class _ClearAvailabilityButton(discord.ui.Button["AvailabilityView"]):
    def __init__(self) -> None:
        super().__init__(label="Clear", style=discord.ButtonStyle.danger)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return

        view._capture_message(interaction=interaction)
        if not await defer_and_authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
            deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
        ):
            return

        try:
            state = await load_user_availability(user=interaction.user, use_cache=True)
        except AvailabilityError as err:
            await edit_ephemeral_deferred_error(
                interaction=interaction,
                message=format_availability_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to load user availability for clear in server %s", getattr(view.guild, "id", None))
            await edit_ephemeral_deferred_error(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        if not state.has_availability:
            try:
                await view._reload_and_edit_parent(viewer_user=interaction.user)
            except Exception:
                logger.exception(
                    "Failed to reload availability card after empty clear check in server %s",
                    getattr(view.guild, "id", None),
                )
            await edit_ephemeral_deferred_error(
                interaction=interaction,
                message=format_availability_nothing_to_clear_message(scope=AvailabilityClearScope.ALL),
            )
            return

        confirm_view = AvailabilityClearConfirmView(
            view_ctx=view.view_ctx,
            scope=AvailabilityClearScope.ALL,
            state=state,
            is_ephemeral=True,
            on_confirmed=view.handle_availability_cleared,
        )
        await edit_original_view(interaction=interaction, view=confirm_view)
        confirm_view.interaction = interaction


class AvailabilityView(ViewContextMixin, discord.ui.LayoutView):
    """Components V2 availability card for public UTC schedules and ephemeral localized/self views."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        effective_view: EffectiveAvailabilityView,
        target_user: discord.abc.User | None = None,
        target_display_name: str | None = None,
        days: int = DEFAULT_EFFECTIVE_VIEW_DAYS,
        is_ephemeral: bool = False,
        show_edit_controls: bool = False,
        show_timezone_button: bool | None = None,
        interaction: discord.Interaction | None = None,
        timeout: float | None = AVAILABILITY_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        has_visible_schedule = effective_view.target_has_availability and not effective_view.target_is_paused
        has_tz_button = (
            effective_view.forced_utc and has_visible_schedule and not is_ephemeral
            if show_timezone_button is None
            else show_timezone_button
        )
        has_edit_row = (
            show_edit_controls and effective_view.is_self and is_ephemeral and effective_view.target_has_timezone
        )
        resolved_timeout = timeout if (has_tz_button or has_edit_row) else None
        super().__init__(timeout=resolved_timeout)

        self.view_ctx = view_ctx
        self.effective_view = effective_view
        self.target_user_id = effective_view.target_user_id
        self.days = days
        self.is_ephemeral = is_ephemeral
        self.show_edit_controls = show_edit_controls
        self._shows_timezone_button = has_tz_button
        self._shows_edit_row = has_edit_row
        self.interaction = interaction
        self.message: discord.Message | None = None
        self._disabled = False

        self.target_display_name = (
            target_display_name if target_display_name is not None else _extract_user_display_name(user=target_user)
        )

        self.timezone_button = _ViewInMyTimezoneButton()
        self.edit_weekly_button = _EditWeeklyButton()
        self.edit_special_button = _EditSpecialButton()
        self.clear_button = _ClearAvailabilityButton()
        self.container: discord.ui.Container

        self._sync_buttons()
        self.render_layout()

    @property
    def _has_visible_schedule(self) -> bool:
        return self.effective_view.target_has_availability and not self.effective_view.target_is_paused

    def _capture_message(self, *, interaction: discord.Interaction) -> None:
        if not self.is_ephemeral and self.message is None and interaction.message is not None:
            self.message = interaction.message

    def _sync_buttons(self) -> None:
        self.timezone_button.disabled = self._disabled or not self._has_visible_schedule
        self.edit_weekly_button.disabled = self._disabled or not self.effective_view.target_has_timezone
        self.edit_special_button.disabled = self._disabled or not self.effective_view.target_has_timezone
        self.clear_button.disabled = (
            self._disabled
            or not self.effective_view.target_has_timezone
            or not self.effective_view.target_has_availability
        )

    def _build_action_row(self) -> discord.ui.ActionRow | None:
        if self._shows_timezone_button:
            return discord.ui.ActionRow(self.timezone_button)
        if self._shows_edit_row:
            return discord.ui.ActionRow(
                self.edit_weekly_button,
                self.edit_special_button,
                self.clear_button,
            )
        return None

    def render_layout(self, *, note: str | None = None) -> None:
        self._sync_buttons()
        has_visible_schedule = self._has_visible_schedule
        header_text = format_availability_view_header(
            view=self.effective_view,
            is_ephemeral=self.is_ephemeral,
            target_display_name=self.target_display_name,
            days=self.days if has_visible_schedule else None,
            note=note,
        )
        header_item = discord.ui.TextDisplay(header_text)
        reference_date = self.effective_view.display_timezone.local_time.date()
        if not has_visible_schedule:
            primary_body_item = discord.ui.TextDisplay(
                format_availability_view_empty_body(
                    view=self.effective_view,
                    is_ephemeral=self.is_ephemeral,
                )
            )
        else:
            days_body = format_effective_availability_days(
                days=self.effective_view.effective_days,
                reference_date=reference_date,
            )
            primary_body_item = discord.ui.TextDisplay(days_body)

        container_items: list[discord.ui.Item] = [
            header_item,
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            primary_body_item,
        ]

        if has_visible_schedule:
            if self.effective_view.further_special_days:
                special_body = format_further_special_days(
                    days=self.effective_view.further_special_days,
                    reference_date=reference_date,
                )
                container_items.extend(
                    [
                        discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
                        discord.ui.TextDisplay(f"### Upcoming Special Hours\n{special_body}"),
                    ]
                )
            footer_text = format_availability_view_footer(view=self.effective_view)
            if footer_text is not None:
                container_items.extend(
                    [
                        discord.ui.Separator(visible=False, spacing=discord.SeparatorSpacing.small),
                        discord.ui.TextDisplay(footer_text),
                    ]
                )

        action_row = self._build_action_row()
        if action_row is not None:
            container_items.extend(
                [
                    discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
                    action_row,
                ]
            )

        self.container = discord.ui.Container(
            *container_items,
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    async def _reload_and_edit_parent(
        self,
        *,
        viewer_user: discord.User | discord.Member,
        note: str | None = None,
    ) -> None:
        fresh = await load_availability_view(
            target_user=self.target_user_id,
            viewer_user=viewer_user,
            force_utc=self.effective_view.forced_utc,
            days=self.days,
            use_cache=True,
        )
        self.effective_view = fresh
        self.render_layout(note=note)
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="availability card",
        )

    async def handle_schedule_saved(
        self,
        interaction: discord.Interaction,
        result: SaveAvailabilityResult,
    ) -> None:
        note = "Updated your availability." if result.changed else "No changes were made to your availability."
        await self._reload_and_edit_parent(viewer_user=interaction.user, note=note)

    async def handle_availability_cleared(
        self,
        interaction: discord.Interaction,
        result: ClearUserAvailabilityResult,
    ) -> None:
        await self._reload_and_edit_parent(
            viewer_user=interaction.user,
            note=format_availability_cleared_message(result=result),
        )

    def disable_all(self) -> None:
        self._disabled = True
        self._sync_buttons()

    async def on_timeout(self) -> None:
        self.disable_all()
        self.render_layout()
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="availability card",
        )
