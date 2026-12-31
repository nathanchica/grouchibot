import logging

import discord

from services.availability.actions import (
    load_availability_view,
    load_user_availability,
    pause_user_availability,
    unpause_user_availability,
)
from services.availability.errors import AvailabilityError
from services.availability.types import (
    DEFAULT_EFFECTIVE_VIEW_DAYS,
    AvailabilityClearScope,
    ClearUserAvailabilityResult,
    EffectiveAvailabilityView,
    SaveAvailabilityResult,
)
from services.errors import AdminPermissionError
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR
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
    format_availability_display_update_failed_message,
    format_availability_error_message,
    format_availability_not_set_message,
    format_availability_nothing_to_clear_message,
    format_availability_pause_toggle_confirmation,
    format_availability_paused_banner,
    format_availability_view_empty_body,
    format_availability_view_footer,
    format_availability_view_header,
    format_availability_view_self_instructions,
    format_effective_availability_days,
    format_further_special_days,
)
from views.availability.launcher_view import AvailabilityEditLauncherView
from views.availability.modals import AvailabilityModalKind, build_availability_modal
from views.components import edit_view_from_interaction, safe_edit_layout_view
from views.context import ViewContext, ViewContextMixin
from views.formatting import sanitize_db_error_message
from views.interaction_auth import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    authorize_caller_interaction,
    defer_and_authorize_admin_interaction,
    defer_and_authorize_caller_interaction,
    defer_and_authorize_guild_user_interaction,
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
            show_admin_pause_control=False,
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


class _TogglePauseButton(discord.ui.Button["AvailabilityView"]):
    def __init__(self) -> None:
        super().__init__(label="Pause", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        # Phase 1: Authorize the caller (or re-verify server admin rights for another member's card) and defer.
        is_self_card = view.effective_view.is_self
        if is_self_card:
            authorized = await defer_and_authorize_caller_interaction(
                interaction=interaction,
                author_id=view.author_id,
                caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
                deferred_mode=DeferredNoticeMode.MESSAGE_UPDATE,
            )
        else:
            authorized = await defer_and_authorize_admin_interaction(
                interaction=interaction,
                author_id=view.author_id,
                deferred_mode=DeferredNoticeMode.MESSAGE_UPDATE,
            )
        if not authorized:
            return

        # Ignore overlapping clicks while a toggle request is already running.
        if view._is_toggling_pause:
            return
        view._is_toggling_pause = True
        try:
            # Phase 2: Toggle persisted pause state (passing the Member object for admin checks).
            action_fn = unpause_user_availability if view.effective_view.target_is_paused else pause_user_availability
            ctx = view.sync_guild_context(interaction=interaction)
            target_arg = (
                interaction.user
                if is_self_card
                else (
                    view.target_user
                    if isinstance(view.target_user, discord.User | discord.Member)
                    else view.target_user_id
                )
            )
            try:
                result = await action_fn(
                    user=target_arg,
                    actor=interaction.user,
                    ctx=ctx,
                    verify_target_member=not is_self_card,
                )
            except AdminPermissionError:
                await send_ephemeral_notice(interaction=interaction, message=ADMIN_PERMISSION_ERROR)
                return
            except AvailabilityError as err:
                await send_ephemeral_notice(
                    interaction=interaction,
                    message=format_availability_error_message(error=err),
                )
                return
            except Exception as err:
                logger.exception(
                    "Failed to toggle availability pause state for target %s in server %s",
                    view.target_user_id,
                    ctx.guild_id,
                )
                await send_ephemeral_notice(
                    interaction=interaction,
                    message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
                )
                return

            # Phase 3: Always reload and redraw in-place so stale states (already toggled or cleared) stay synced.
            try:
                fresh = await load_availability_view(
                    target_user=view.target_user_id,
                    viewer_user=interaction.user,
                    force_utc=view.effective_view.forced_utc,
                    days=view.days,
                    use_cache=True,
                )
            except (AvailabilityError, Exception) as err:
                # Phase 2 already committed, so report the real toggle outcome instead of a misleading failure.
                if not isinstance(err, AvailabilityError):
                    logger.exception(
                        "Failed to reload availability card after pause toggle for target %s in server %s",
                        view.target_user_id,
                        ctx.guild_id,
                    )
                confirmation = format_availability_pause_toggle_confirmation(
                    result=result,
                    target_user_id=None if is_self_card else view.target_user_id,
                )
                await send_ephemeral_notice(
                    interaction=interaction,
                    message=format_availability_display_update_failed_message(
                        confirmation=confirmation,
                        changed=result.changed,
                        is_self=is_self_card,
                    ),
                )
                return

            view.effective_view = fresh
            if not view._has_interactive_controls:
                view.stop()
            view.render_layout()
            await edit_view_from_interaction(interaction=interaction, view=view)
        finally:
            view._is_toggling_pause = False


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
        show_admin_pause_control: bool = False,
        show_timezone_button: bool | None = None,
        interaction: discord.Interaction | None = None,
        timeout: float | None = AVAILABILITY_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        # Populate visibility fields first so __init__ computes timeout from the same properties as render_layout.
        self.view_ctx = view_ctx
        self.effective_view = effective_view
        self.target_user: discord.abc.User | None = target_user
        self.target_user_id = effective_view.target_user_id
        self.days = days
        self.is_ephemeral = is_ephemeral
        self.show_edit_controls = show_edit_controls
        self.show_admin_pause_control = show_admin_pause_control
        self._show_timezone_button_override = show_timezone_button
        self.interaction = interaction
        self.message: discord.Message | None = None
        self._disabled = False
        self._is_toggling_pause = False

        super().__init__(timeout=timeout if self._has_interactive_controls else None)

        self.target_display_name = (
            target_display_name if target_display_name is not None else _extract_user_display_name(user=target_user)
        )

        self.timezone_button = _ViewInMyTimezoneButton()
        self.edit_weekly_button = _EditWeeklyButton()
        self.edit_special_button = _EditSpecialButton()
        self.pause_button = _TogglePauseButton()
        self.clear_button = _ClearAvailabilityButton()
        self.container: discord.ui.Container

        self._sync_buttons()
        self.render_layout()

    @property
    def _has_visible_schedule(self) -> bool:
        return self.effective_view.target_has_availability

    @property
    def _shows_timezone_button(self) -> bool:
        if self._show_timezone_button_override is not None:
            return self._show_timezone_button_override
        return self.effective_view.forced_utc and self._has_visible_schedule and not self.is_ephemeral

    @property
    def _shows_edit_row(self) -> bool:
        return (
            not self._shows_timezone_button
            and self.show_edit_controls
            and self.effective_view.is_self
            and self.is_ephemeral
            and self.effective_view.target_has_timezone
        )

    @property
    def _shows_admin_pause_row(self) -> bool:
        return (
            not self._shows_timezone_button
            and self.show_admin_pause_control
            and not self.effective_view.is_self
            and self.is_ephemeral
            and self.effective_view.target_has_availability
        )

    @property
    def _shows_pause_control(self) -> bool:
        return self._shows_edit_row or self._shows_admin_pause_row

    @property
    def _has_interactive_controls(self) -> bool:
        return self._shows_timezone_button or self._shows_edit_row or self._shows_admin_pause_row

    def _capture_message(self, *, interaction: discord.Interaction) -> None:
        if not self.is_ephemeral and self.message is None and interaction.message is not None:
            self.message = interaction.message

    def _sync_buttons(self) -> None:
        self.timezone_button.disabled = self._disabled or not self._has_visible_schedule
        self.edit_weekly_button.disabled = self._disabled or not self.effective_view.target_has_timezone
        self.edit_special_button.disabled = self._disabled or not self.effective_view.target_has_timezone
        is_paused = self.effective_view.target_is_paused
        self.pause_button.label = "Unpause" if is_paused else "Pause"
        self.pause_button.style = discord.ButtonStyle.success if is_paused else discord.ButtonStyle.secondary
        self.pause_button.disabled = (
            self._disabled
            or not self.effective_view.target_has_availability
            or (self.effective_view.is_self and not self.effective_view.target_has_timezone)
        )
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
                self.pause_button,
                self.clear_button,
            )
        if self._shows_admin_pause_row:
            return discord.ui.ActionRow(self.pause_button)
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
        ]

        if has_visible_schedule and self.effective_view.target_is_paused:
            container_items.append(
                discord.ui.TextDisplay(
                    format_availability_paused_banner(
                        is_self=self.effective_view.is_self,
                        can_unpause=self._shows_pause_control,
                    )
                )
            )

        container_items.append(primary_body_item)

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

        if self._shows_edit_row:
            container_items.extend(
                [
                    discord.ui.Separator(visible=False, spacing=discord.SeparatorSpacing.small),
                    discord.ui.TextDisplay(format_availability_view_self_instructions()),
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
        if not self._has_interactive_controls:
            self.stop()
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
