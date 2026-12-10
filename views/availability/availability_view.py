import logging
from typing import Literal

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
from utils.interactions import send_ephemeral_notice
from views.availability.clear_view import AvailabilityClearConfirmView
from views.availability.formatting import (
    AVAILABILITY_VIEW_TIMEOUT_SECONDS,
    format_availability_cleared_message,
    format_availability_error_message,
    format_availability_timezone_banner,
    format_availability_view_empty_body,
    format_availability_view_footer,
    format_availability_view_header,
    format_effective_availability_days,
    format_further_special_days,
    format_weekly_hours_total,
)
from views.availability.modals import SpecialAvailabilityModal, WeeklyAvailabilityModal
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    ViewContext,
    ViewContextMixin,
    authorize_caller_interaction,
    authorize_guild_user_interaction,
    edit_view_from_interaction,
    safe_edit_layout_view,
    sanitize_db_error_message,
)

logger = logging.getLogger(__name__)


def _extract_user_display_name(*, user: object | None) -> str | None:
    raw_name = getattr(user, "display_name", None) if user is not None else None
    if isinstance(raw_name, str) and raw_name.strip():
        return raw_name.strip()
    return None


def _extract_user_avatar_url(*, user: object | None) -> str | None:
    asset = getattr(user, "display_avatar", None) if user is not None else None
    raw_url = getattr(asset, "url", None) if asset is not None else None
    if isinstance(raw_url, str) and raw_url.strip():
        return raw_url.strip()
    return None


async def _edit_deferred_ephemeral_error(*, interaction: discord.Interaction, message: str) -> None:
    try:
        await interaction.edit_original_response(
            content=message,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException:
        guild = getattr(interaction, "guild", None)
        guild_id = getattr(guild, "id", None) or getattr(interaction, "guild_id", None)
        logger.warning(
            "Failed to edit deferred ephemeral availability response in server %s",
            guild_id,
            exc_info=True,
        )


async def _open_self_edit_modal(
    *,
    view: "AvailabilityView",
    interaction: discord.Interaction,
    kind: Literal["weekly", "special"],
) -> None:
    if not await authorize_caller_interaction(
        interaction=interaction,
        author_id=view.author_id,
        caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
    ):
        return

    try:
        state = await load_user_availability(user=interaction.user, use_cache=False)
    except AvailabilityError as err:
        await send_ephemeral_notice(
            interaction=interaction,
            message=format_availability_error_message(error=err),
        )
        return
    except Exception as err:
        logger.exception(
            "Failed to load user availability for modal edit in server %s", getattr(view.guild, "id", None)
        )
        await send_ephemeral_notice(
            interaction=interaction,
            message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
        )
        return

    if state.timezone_info is None:
        await send_ephemeral_notice(
            interaction=interaction,
            message=format_availability_error_message(
                error=AvailabilityError.timezone_required(user_id=view.author_id)
            ),
        )
        return

    modal: WeeklyAvailabilityModal | SpecialAvailabilityModal
    if kind == "weekly":
        modal = WeeklyAvailabilityModal(
            state=state,
            author_id=view.author_id,
            on_success=view.handle_schedule_saved,
        )
    else:
        modal = SpecialAvailabilityModal(
            state=state,
            author_id=view.author_id,
            on_success=view.handle_schedule_saved,
        )
    await interaction.response.send_modal(modal)


class _ViewInMyTimezoneButton(discord.ui.Button["AvailabilityView"]):
    def __init__(self) -> None:
        super().__init__(label="View in My Timezone", style=discord.ButtonStyle.primary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        if not await authorize_guild_user_interaction(interaction=interaction):
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            localized = await load_availability_view(
                target_user=view.target_user_id,
                viewer_user=interaction.user,
                force_utc=False,
                days=view.days,
                use_cache=False,
            )
        except AvailabilityError as err:
            await _edit_deferred_ephemeral_error(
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
            await _edit_deferred_ephemeral_error(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        localized_view = AvailabilityView(
            view_ctx=ViewContext.from_interaction(interaction=interaction, embed_color=view.embed_color),
            effective_view=localized,
            target_display_name=view.target_display_name,
            target_avatar_url=view.target_avatar_url,
            days=view.days,
            is_ephemeral=True,
            show_edit_controls=False,
            show_timezone_button=False,
        )
        await interaction.edit_original_response(
            view=localized_view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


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

        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        try:
            state = await load_user_availability(user=interaction.user, use_cache=False)
        except AvailabilityError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_availability_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to load user availability for clear in server %s", getattr(view.guild, "id", None))
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        if not state.has_availability:
            await view.reload_and_edit_from_interaction(interaction=interaction)
            await send_ephemeral_notice(
                interaction=interaction,
                message="You don't have any saved availability to clear.",
            )
            return

        confirm_view = AvailabilityClearConfirmView(
            view_ctx=view.view_ctx,
            scope=AvailabilityClearScope.ALL,
            state=state,
            is_ephemeral=True,
            on_confirmed=view.handle_availability_cleared,
        )
        await interaction.response.send_message(
            view=confirm_view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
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
        target_avatar_url: str | None = None,
        days: int = DEFAULT_EFFECTIVE_VIEW_DAYS,
        is_ephemeral: bool = False,
        show_edit_controls: bool = False,
        show_timezone_button: bool | None = None,
        interaction: discord.Interaction | None = None,
        timeout: float | None = AVAILABILITY_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        has_tz_button = (
            effective_view.forced_utc and effective_view.target_has_availability and not is_ephemeral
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
        self.target_avatar_url = (
            target_avatar_url if target_avatar_url is not None else _extract_user_avatar_url(user=target_user)
        )

        self.timezone_button = _ViewInMyTimezoneButton()
        self.edit_weekly_button = _EditWeeklyButton()
        self.edit_special_button = _EditSpecialButton()
        self.clear_button = _ClearAvailabilityButton()
        self.thumbnail: discord.ui.Thumbnail | None = None
        self.header_section: discord.ui.Section | None = None
        self.container: discord.ui.Container

        self._sync_buttons()
        self.render_layout()

    def _capture_message(self, *, interaction: discord.Interaction) -> None:
        if not self.is_ephemeral and self.message is None and interaction.message is not None:
            self.message = interaction.message

    def _sync_buttons(self) -> None:
        self.timezone_button.disabled = self._disabled or not self.effective_view.target_has_availability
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
        header_text = format_availability_view_header(
            view=self.effective_view,
            is_ephemeral=self.is_ephemeral,
            target_display_name=self.target_display_name,
            note=note,
        )
        header_item = discord.ui.TextDisplay(header_text)
        container_items: list[discord.ui.Item] = []
        if self.target_avatar_url is not None:
            self.thumbnail = discord.ui.Thumbnail(self.target_avatar_url)
            self.header_section = discord.ui.Section(header_item, accessory=self.thumbnail)
            container_items.append(self.header_section)
        else:
            self.thumbnail = None
            self.header_section = None
            container_items.append(header_item)

        if not self.effective_view.target_has_availability:
            container_items.extend(
                [
                    discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
                    discord.ui.TextDisplay(
                        format_availability_view_empty_body(
                            view=self.effective_view,
                            is_ephemeral=self.is_ephemeral,
                        )
                    ),
                ]
            )
        else:
            days_heading = "Next 7 Days" if self.days == DEFAULT_EFFECTIVE_VIEW_DAYS else f"Next {self.days} Days"
            days_body = format_effective_availability_days(days=self.effective_view.effective_days)
            container_items.extend(
                [
                    discord.ui.TextDisplay(format_availability_timezone_banner(view=self.effective_view)),
                    discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
                    discord.ui.TextDisplay(f"**{days_heading}**\n{days_body}"),
                ]
            )
            if self.effective_view.further_special_days:
                special_body = format_further_special_days(days=self.effective_view.further_special_days)
                container_items.extend(
                    [
                        discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
                        discord.ui.TextDisplay(f"**Upcoming Special Hours**\n{special_body}"),
                    ]
                )
            footer_text = format_availability_view_footer(
                view=self.effective_view,
                show_timezone_hint=self._shows_timezone_button,
            )
            if footer_text is not None:
                container_items.append(discord.ui.TextDisplay(footer_text))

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

    async def reload_and_edit_from_interaction(
        self,
        *,
        interaction: discord.Interaction,
        note: str | None = None,
    ) -> None:
        fresh = await load_availability_view(
            target_user=self.target_user_id,
            viewer_user=interaction.user,
            force_utc=self.effective_view.forced_utc,
            days=self.days,
            use_cache=False,
        )
        self.effective_view = fresh
        self.render_layout(note=note)
        await edit_view_from_interaction(interaction=interaction, view=self)

    async def handle_schedule_saved(
        self,
        interaction: discord.Interaction,
        result: SaveAvailabilityResult,
    ) -> None:
        if not result.changed:
            note = "No changes were made to your availability."
        elif result.weekly_windows:
            total_label = format_weekly_hours_total(total_minutes=result.total_weekly_minutes)
            note = f"Updated your availability ({total_label}/week recurring)."
        else:
            note = "Updated your availability."
        await self.reload_and_edit_from_interaction(interaction=interaction, note=note)

    async def handle_availability_cleared(
        self,
        interaction: discord.Interaction,
        result: ClearUserAvailabilityResult,
    ) -> None:
        fresh = await load_availability_view(
            target_user=self.target_user_id,
            viewer_user=interaction.user,
            force_utc=self.effective_view.forced_utc,
            days=self.days,
            use_cache=False,
        )
        self.effective_view = fresh
        self.render_layout(note=format_availability_cleared_message(result=result))
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="availability card",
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
