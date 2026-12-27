"""Interactive Discord view for the rotation v2 12-hour team schedule timeline."""

import asyncio
import logging
from collections.abc import Mapping
from datetime import datetime
from uuid import UUID

import discord

from data.rotation_v2.types import RotationTeamRecord
from services.rotation_v2.common import RotationRef, TeamRef
from services.rotation_v2.constants import MAX_ROTATION_TEAMS
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.queries import RotationScheduleViewResult, get_rotation_schedule
from services.user_settings.actions import load_user_settings
from utils.constants import GENERIC_ERROR
from utils.interactions import DeferredNoticeMode, edit_ephemeral_deferred_error, send_ephemeral_notice
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    ViewContext,
    ViewContextMixin,
    defer_and_authorize_caller_interaction,
    defer_and_authorize_guild_user_interaction,
    format_select_option_text,
    sanitize_db_error_message,
)
from views.rotation_v2.formatting.common import (
    ROTATION_NO_LONGER_EXISTS_ERROR,
    ROTATION_VIEW_TIMEOUT_SECONDS,
)
from views.rotation_v2.formatting.errors import format_rotation_v2_error_message
from views.rotation_v2.schedule_image import (
    RotationSchedulePayload,
    build_rotation_schedule_payload,
    resolve_schedule_player_labels,
)

logger = logging.getLogger(__name__)


def _build_team_options(
    *,
    teams: tuple[RotationTeamRecord, ...],
    selected_team_id: UUID | None,
) -> list[discord.SelectOption]:
    """Builds up to 25 ordered team switcher options with the active team marked default."""
    ordered = sorted(teams, key=lambda item: (item.sort_order, item.name.lower()))[:MAX_ROTATION_TEAMS]
    return [
        discord.SelectOption(
            label=format_select_option_text(text=team.name, fallback=f"Team {idx}"),
            value=str(team.id),
            default=(selected_team_id is not None and team.id == selected_team_id),
        )
        for idx, team in enumerate(ordered, start=1)
    ]


def _resolve_selected_team_ref(
    *,
    schedule: RotationScheduleViewResult,
    target_team_id: UUID | None,
) -> TeamRef | None:
    if target_team_id is not None:
        return TeamRef.by_id(target_team_id)
    if schedule.selected_team is not None:
        return TeamRef.by_id(schedule.selected_team.id)
    return None


class _ViewInMyTimezoneButton(discord.ui.Button["RotationScheduleView"]):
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

        await view._send_personal_timezone_schedule(interaction=interaction)


class _RefreshScheduleButton(discord.ui.Button["RotationScheduleView"]):
    def __init__(self) -> None:
        super().__init__(label="Refresh", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        # Public schedule boards allow any unrestricted guild member to refresh; private ones are caller-only.
        if view.is_public:
            authorized = await defer_and_authorize_guild_user_interaction(
                interaction=interaction,
                deferred_mode=DeferredNoticeMode.MESSAGE_UPDATE,
            )
        else:
            authorized = await defer_and_authorize_caller_interaction(
                interaction=interaction,
                author_id=view.author_id,
                caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
                deferred_mode=DeferredNoticeMode.MESSAGE_UPDATE,
            )
        if not authorized:
            return

        await view._reload_and_edit(interaction=interaction, target_team_id=None)


class _ScheduleTeamSelect(discord.ui.Select["RotationScheduleView"]):
    def __init__(self, *, options: list[discord.SelectOption]) -> None:
        super().__init__(
            placeholder="Switch team...",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        if not await defer_and_authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
            deferred_mode=DeferredNoticeMode.MESSAGE_UPDATE,
        ):
            return

        if not self.values:
            return
        try:
            selected_team_id = UUID(self.values[0])
        except ValueError:
            await send_ephemeral_notice(interaction=interaction, message=GENERIC_ERROR)
            return

        await view._reload_and_edit(interaction=interaction, target_team_id=selected_team_id)


class RotationScheduleView(ViewContextMixin, discord.ui.View):
    """Interactive Discord view showing a 12-hour team schedule with refresh, team switching, and TZ preview."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        schedule: RotationScheduleViewResult,
        player_labels: Mapping[int, str] | None = None,
        timezone: str | None = None,
        is_public: bool = False,
        is_ephemeral: bool | None = None,
        interaction: discord.Interaction | None = None,
        timeout: float = ROTATION_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.schedule = schedule
        self.player_labels: dict[int, str] = dict(player_labels) if player_labels is not None else {}
        self.timezone = timezone
        self.is_public = is_public
        self.is_ephemeral = (not is_public) if is_ephemeral is None else is_ephemeral
        self.interaction = interaction
        self.message: discord.Message | None = None
        self._render_seq: int = 0
        self._update_lock = asyncio.Lock()

        self.timezone_button: _ViewInMyTimezoneButton | None = None
        if self.is_public:
            self.timezone_button = _ViewInMyTimezoneButton()
            self.add_item(self.timezone_button)

        self.refresh_button = _RefreshScheduleButton()
        self.add_item(self.refresh_button)

        self.team_select: _ScheduleTeamSelect | None = None
        self._sync_team_select()

    def _capture_message(self, *, interaction: discord.Interaction) -> None:
        if not self.is_ephemeral and self.message is None and interaction.message is not None:
            self.message = interaction.message

    def _sync_team_select(self) -> None:
        selected_id = self.schedule.selected_team.id if self.schedule.selected_team is not None else None
        if len(self.schedule.teams) > 1:
            options = _build_team_options(teams=self.schedule.teams, selected_team_id=selected_id)
            if self.team_select is None:
                self.team_select = _ScheduleTeamSelect(options=options)
                self.add_item(self.team_select)
            else:
                self.team_select.options = options
        elif self.team_select is not None:
            self.remove_item(self.team_select)
            self.team_select = None

    async def _safe_edit_timeout_message(self) -> None:
        # Prefer self.message whenever available (a captured InteractionMessage or follow-up
        # WebhookMessage), falling back to the original interaction response if unavailable
        # or if editing fails for an ephemeral view.
        if self.message is not None:
            try:
                await self.message.edit(view=self)
                return
            except (discord.NotFound, discord.HTTPException):
                logger.debug("Could not edit timed-out rotation schedule message %s", getattr(self.message, "id", None))
                if not self.is_ephemeral:
                    return

        if self.interaction is None:
            return
        try:
            await self.interaction.edit_original_response(view=self)
        except (discord.NotFound, discord.HTTPException):
            logger.debug("Could not edit timed-out rotation schedule original response")

    async def _handle_rotation_missing(self, *, interaction: discord.Interaction) -> None:
        self.disable_all()
        self.stop()
        try:
            await interaction.edit_original_response(view=self)
        except (discord.NotFound, discord.HTTPException):
            logger.debug("Could not disable controls on deleted rotation schedule message")
        await send_ephemeral_notice(interaction=interaction, message=ROTATION_NO_LONGER_EXISTS_ERROR)

    async def _fetch_schedule_with_team_fallback(
        self,
        *,
        server_id: int,
        team_ref: TeamRef | None,
        now_utc: datetime | None,
    ) -> RotationScheduleViewResult:
        """Loads the schedule for `team_ref`, retrying with the default team if `team_ref` was deleted."""
        try:
            return await get_rotation_schedule(
                server_id=server_id,
                rotation=RotationRef.by_id(self.schedule.rotation.id),
                team=team_ref,
                now_utc=now_utc,
            )
        except RotationV2ServiceError as err:
            # Fall back to the rotation's default team if the previously selected team was deleted.
            if err.code is RotationV2ErrorCode.TEAM_NOT_FOUND and team_ref is not None:
                return await get_rotation_schedule(
                    server_id=server_id,
                    rotation=RotationRef.by_id(self.schedule.rotation.id),
                    team=None,
                    now_utc=now_utc,
                )
            raise

    async def _send_personal_timezone_schedule(self, *, interaction: discord.Interaction) -> None:
        # _ViewInMyTimezoneButton defers with EPHEMERAL_THINKING, so every notice, error, and final
        # payload must replace the original deferred ephemeral response instead of sending a follow-up.
        ctx = self.sync_guild_context(interaction=interaction)
        try:
            settings_snapshot = await load_user_settings(
                user=interaction.user.id,
                use_cache=True,
                curr_time=ctx.curr_time,
            )
        except Exception as err:
            logger.exception("Failed to load user settings for schedule TZ view (user %s)", interaction.user.id)
            await edit_ephemeral_deferred_error(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        if settings_snapshot.timezone_info is None:
            await edit_ephemeral_deferred_error(
                interaction=interaction,
                message="Set your personal timezone with `/settings timezone` to view the schedule in your local time.",
            )
            return

        team_ref = _resolve_selected_team_ref(schedule=self.schedule, target_team_id=None)
        try:
            fresh = await self._fetch_schedule_with_team_fallback(
                server_id=ctx.guild_id,
                team_ref=team_ref,
                now_utc=ctx.curr_time,
            )
        except RotationV2ServiceError as err:
            await edit_ephemeral_deferred_error(
                interaction=interaction,
                message=format_rotation_v2_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception(
                "Failed to load personal schedule for rotation %s in server %s",
                self.schedule.rotation.id,
                ctx.guild_id,
            )
            await edit_ephemeral_deferred_error(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        labels = await resolve_schedule_player_labels(
            result=fresh,
            guild=ctx.guild,
            bot=ctx.bot,
            existing=self.player_labels,
        )
        personal_view = RotationScheduleView(
            view_ctx=ViewContext.from_interaction(
                interaction=interaction,
                embed_color=self.embed_color,
                bot=ctx.bot,
            ),
            schedule=fresh,
            player_labels=labels,
            timezone=settings_snapshot.timezone_info.iana,
            is_public=False,
            is_ephemeral=True,
            interaction=interaction,
        )
        payload = await personal_view.build_current_payload()
        # Replace the deferred ephemeral thinking response and stop the view if the edit fails.
        try:
            sent = await interaction.edit_original_response(
                embed=payload.embed,
                attachments=[payload.file] if payload.file is not None else [],
                view=personal_view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception:
            personal_view.stop()
            raise
        personal_view.message = sent

    async def _reload_and_edit(
        self,
        *,
        interaction: discord.Interaction,
        target_team_id: UUID | None,
    ) -> None:
        async with self._update_lock:
            if self.is_finished():
                return

            ctx = self.sync_guild_context(interaction=interaction)
            team_ref = _resolve_selected_team_ref(schedule=self.schedule, target_team_id=target_team_id)
            try:
                fresh = await self._fetch_schedule_with_team_fallback(
                    server_id=ctx.guild_id,
                    team_ref=team_ref,
                    now_utc=ctx.curr_time,
                )
            except RotationV2ServiceError as err:
                if err.code is RotationV2ErrorCode.ROTATION_NOT_FOUND:
                    await self._handle_rotation_missing(interaction=interaction)
                    return
                await send_ephemeral_notice(
                    interaction=interaction,
                    message=format_rotation_v2_error_message(error=err),
                )
                return
            except Exception as err:
                logger.exception(
                    "Failed to refresh rotation schedule %s in server %s",
                    self.schedule.rotation.id,
                    ctx.guild_id,
                )
                await send_ephemeral_notice(
                    interaction=interaction,
                    message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
                )
                return

            labels = await resolve_schedule_player_labels(
                result=fresh,
                guild=ctx.guild,
                bot=ctx.bot,
                existing=self.player_labels,
            )
            if self.is_finished():
                return

            self.schedule = fresh
            self.player_labels = labels
            self._render_seq += 1
            self._sync_team_select()

            payload = await self.build_current_payload()
            await interaction.edit_original_response(
                embed=payload.embed,
                attachments=[payload.file] if payload.file is not None else [],
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    async def build_current_payload(self) -> RotationSchedulePayload:
        """Builds the active schedule PNG attachment or fallback embed for the current state."""
        return await build_rotation_schedule_payload(
            result=self.schedule,
            player_labels=self.player_labels,
            timezone=self.timezone,
            embed_color=self.embed_color,
            render_seq=self._render_seq,
        )

    def disable_all(self) -> None:
        """Disables all interactive controls attached to this schedule view."""
        if self.timezone_button is not None:
            self.timezone_button.disabled = True
        self.refresh_button.disabled = True
        if self.team_select is not None:
            self.team_select.disabled = True

    async def on_timeout(self) -> None:
        """Disables controls and edits the original schedule message when the view expires."""
        async with self._update_lock:
            self.disable_all()
            await self._safe_edit_timeout_message()
