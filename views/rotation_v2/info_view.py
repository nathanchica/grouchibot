"""Live-refreshing rotation v2 overview card with Team Inspector, Roster pagination, and Schedule shortcut."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Literal
from uuid import UUID

import discord

from data.rotation_v2.constants import RotationStatus
from data.rotation_v2.types import RotationSummary, RotationTeamSummary
from services.classicrank.constants import CLASSICRANK_LIST_SOURCE_FOOTER
from services.context import GuildContext
from services.party.types import PartyRoleWarningCode
from services.rotation_v2.common import RotationRef, TeamRef
from services.rotation_v2.constants import MAX_ROTATION_TEAMS
from services.rotation_v2.effects import RotationEffectDispatcher
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.members import JoinRotationResult, RemoveMemberResult, join_rotation, leave_rotation
from services.rotation_v2.queries import (
    RotationRosterPageResult,
    get_rotation_view,
    list_rotation_roster_page,
)
from services.user_settings.actions import load_user_settings
from utils.constants import GENERIC_ERROR
from utils.interactions import (
    DeferredNoticeMode,
    edit_ephemeral_deferred_error,
    get_interaction_deferred_mode,
    send_deferred_ephemeral_notice,
    send_ephemeral_notice,
)
from utils.user import resolve_display_names
from utils.validation import is_strict_int
from views.components import build_paginated_card_items, edit_view_from_interaction, safe_edit_layout_view
from views.context import ViewContext, ViewContextMixin
from views.formatting import format_select_option_text, sanitize_db_error_message
from views.interaction_auth import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    defer_and_authorize_caller_interaction,
    defer_and_authorize_guild_user_interaction,
)
from views.roster import has_character_roster_details
from views.rotation_v2.common import (
    build_interaction_membership_snapshot,
    collect_summary_display_user_ids,
    resolve_rotation_actor,
    resolve_rotation_v2_dispatcher,
    run_optional_role_sync_callback,
    safe_edit_view_from_interaction,
)
from views.rotation_v2.formatting.cards import (
    build_rotation_info_sections,
    build_rotation_roster_entries,
    build_rotation_team_inspector_sections,
    format_rotation_info_header,
    format_rotation_members_roster,
    format_rotation_team_status_summary,
)
from views.rotation_v2.formatting.common import (
    MAX_ROTATION_INLINE_SLOTS,
    ROTATION_MEMBERS_PAGE_SIZE,
    ROTATION_NO_LONGER_EXISTS_ERROR,
    ROTATION_VIEW_TIMEOUT_SECONDS,
)
from views.rotation_v2.formatting.errors import format_rotation_v2_error_message
from views.rotation_v2.formatting.notices import (
    format_rotation_display_update_failed_message,
    format_rotation_joined_message,
    format_rotation_left_message,
)
from views.rotation_v2.schedule_view import (
    fetch_schedule_with_team_fallback,
    send_ephemeral_schedule_view,
)
from views.user_characters.character_view import CharacterRosterSelect

logger = logging.getLogger(__name__)

RotationInfoViewMode = Literal["info", "team", "roster"]
_MembershipAction = Literal["join", "leave"]


def _build_team_select_options(
    *,
    teams: Sequence[RotationTeamSummary],
    status: RotationStatus,
    selected_team_id: UUID | None,
) -> list[discord.SelectOption]:
    """Builds up to 25 `SelectOption` entries ordered by `team.sort_order` for the team inspector."""
    ordered = sorted(teams, key=lambda item: item.sort_order)[:MAX_ROTATION_TEAMS]
    options: list[discord.SelectOption] = []
    for index, team in enumerate(ordered, start=1):
        label = format_select_option_text(text=team.name, fallback=f"Team {index}")
        description = format_rotation_team_status_summary(team=team, status=status)
        options.append(
            discord.SelectOption(
                label=label,
                value=str(team.team_id),
                description=format_select_option_text(text=description, fallback="0 slots"),
                default=(selected_team_id is not None and team.team_id == selected_team_id),
            )
        )
    return options


class _RotationMembershipButton(discord.ui.Button["RotationInfoView"]):
    def __init__(self, *, action: _MembershipAction) -> None:
        if action == "join":
            super().__init__(label="Join", style=discord.ButtonStyle.success)
        else:
            super().__init__(label="Leave", style=discord.ButtonStyle.secondary)
        self.action: _MembershipAction = action

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        if not await defer_and_authorize_guild_user_interaction(interaction=interaction):
            return

        await view._handle_membership_action(interaction=interaction, action=self.action)


class _RotationViewRosterButton(discord.ui.Button["RotationInfoView"]):
    def __init__(self, *, label: str = "Roster", style: discord.ButtonStyle = discord.ButtonStyle.primary) -> None:
        super().__init__(label=label, style=style)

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

        await view._open_roster_page(interaction=interaction, target_page=0)


class _RotationViewScheduleButton(discord.ui.Button["RotationInfoView"]):
    def __init__(self) -> None:
        super().__init__(label="Schedule", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        if view.is_ephemeral:
            authorized = await defer_and_authorize_caller_interaction(
                interaction=interaction,
                author_id=view.author_id,
                caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
                deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
            )
        else:
            authorized = await defer_and_authorize_guild_user_interaction(
                interaction=interaction,
                deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
            )
        if not authorized:
            return

        await view._open_schedule_preview(interaction=interaction)


class _RotationOverviewButton(discord.ui.Button["RotationInfoView"]):
    def __init__(self, *, label: str = "Overview") -> None:
        super().__init__(label=label, style=discord.ButtonStyle.primary)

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

        await view._return_to_overview(interaction=interaction)


class _RotationRosterPaginationButton(discord.ui.Button["RotationInfoView"]):
    def __init__(self, *, label: str, delta: int) -> None:
        super().__init__(label=label, style=discord.ButtonStyle.secondary)
        self.delta = delta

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

        await view._paginate_roster(interaction=interaction, delta=self.delta)


class _RotationTeamInspectorSelect(discord.ui.Select["RotationInfoView"]):
    def __init__(
        self,
        *,
        teams: Sequence[RotationTeamSummary],
        status: RotationStatus,
        selected_team_id: UUID | None,
    ) -> None:
        super().__init__(
            placeholder="Select a team to inspect...",
            min_values=1,
            max_values=1,
            options=_build_team_select_options(
                teams=teams,
                status=status,
                selected_team_id=selected_team_id,
            ),
        )

    def sync_options(
        self,
        *,
        teams: Sequence[RotationTeamSummary],
        status: RotationStatus,
        selected_team_id: UUID | None,
    ) -> None:
        self.options = _build_team_select_options(
            teams=teams,
            status=status,
            selected_team_id=selected_team_id,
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
        ):
            return

        if not self.values:
            return
        try:
            selected_team_id = UUID(self.values[0])
        except ValueError:
            await send_ephemeral_notice(interaction=interaction, message=GENERIC_ERROR)
            return

        await view._inspect_team(interaction=interaction, team_id=selected_team_id)


class RotationInfoView(ViewContextMixin, discord.ui.LayoutView):
    """Live-refreshing rotation v2 card supporting Info, Team Inspector, Roster, and Schedule modes."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        summary: RotationSummary,
        display_names: Mapping[str, str] | None = None,
        roster_page: RotationRosterPageResult | None = None,
        inspected_team_id: UUID | None = None,
        mode: RotationInfoViewMode = "info",
        page_size: int = ROTATION_MEMBERS_PAGE_SIZE,
        known_role_id: int | None = None,
        is_ephemeral: bool = False,
        interaction: discord.Interaction | None = None,
        on_member_joined: (
            Callable[[discord.Interaction, JoinRotationResult], Awaitable[Sequence[PartyRoleWarningCode]]] | None
        ) = None,
        on_member_left: (
            Callable[[discord.Interaction, RemoveMemberResult], Awaitable[Sequence[PartyRoleWarningCode]]] | None
        ) = None,
        dispatcher: RotationEffectDispatcher | None = None,
        timeout: float = ROTATION_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        if not is_strict_int(page_size) or page_size <= 0:
            raise ValueError("page_size must be a positive integer")
        if mode == "roster" and roster_page is None:
            raise ValueError("roster_page is required when mode='roster'")
        if mode == "team":
            if inspected_team_id is None:
                raise ValueError("inspected_team_id is required when mode='team'")
            if not any(team.team_id == inspected_team_id for team in summary.teams):
                raise ValueError("inspected_team_id must match a team in summary.teams")

        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.rotation_id: UUID = summary.rotation.id
        self.summary = summary
        self.roster_page = roster_page
        self.inspected_team_id: UUID | None = inspected_team_id if mode == "team" else None
        self.display_names: dict[str, str] = dict(display_names) if display_names is not None else {}
        self.mode: RotationInfoViewMode = mode
        self._known_role_id = known_role_id
        self.is_ephemeral = is_ephemeral
        self.interaction = interaction
        self.on_member_joined = on_member_joined
        self.on_member_left = on_member_left
        self.dispatcher = dispatcher
        self.page_size = roster_page.page_size if roster_page is not None else page_size
        self.total_pages = roster_page.total_pages if roster_page is not None else 1
        self.page = roster_page.page if roster_page is not None else 0
        self.message: discord.Message | None = None
        self._disabled = False
        self._deleted = False
        self._update_lock = asyncio.Lock()

        self.join_button = _RotationMembershipButton(action="join")
        self.leave_button = _RotationMembershipButton(action="leave")
        self.view_roster_button = _RotationViewRosterButton(label="Roster", style=discord.ButtonStyle.primary)
        self.team_roster_button = _RotationViewRosterButton(label="Roster", style=discord.ButtonStyle.secondary)
        self.schedule_button = _RotationViewScheduleButton()
        self.overview_button = _RotationOverviewButton(label="Overview")
        self.team_select = _RotationTeamInspectorSelect(
            teams=summary.teams,
            status=summary.rotation.status,
            selected_team_id=self.inspected_team_id,
        )

        self.prev_button = _RotationRosterPaginationButton(label="◀ Previous", delta=-1)
        self.rotation_info_button = _RotationOverviewButton(label="Rotation info")
        self.next_button = _RotationRosterPaginationButton(label="Next ▶", delta=1)
        self.roster_character_select = CharacterRosterSelect(
            on_capture_message=lambda interaction: self._capture_message(interaction=interaction),
            on_reset_selection=self.reset_roster_selection,
        )

        self.container: discord.ui.Container
        self._sync_buttons()
        self.render_active_layout()

    def _capture_message(self, *, interaction: discord.Interaction) -> None:
        if not self.is_ephemeral and self.message is None and interaction.message is not None:
            self.message = interaction.message

    def _should_show_team_select(self) -> bool:
        return self.summary.slot_count > MAX_ROTATION_INLINE_SLOTS and len(self.team_select.options) > 0

    def _build_active_action_row(self) -> discord.ui.ActionRow:
        if self.mode == "roster":
            return discord.ui.ActionRow(self.prev_button, self.rotation_info_button, self.next_button)
        if self.mode == "team":
            return discord.ui.ActionRow(
                self.overview_button,
                self.join_button,
                self.leave_button,
                self.team_roster_button,
                self.schedule_button,
            )
        return discord.ui.ActionRow(
            self.join_button,
            self.leave_button,
            self.view_roster_button,
            self.schedule_button,
        )

    def _mount_container(self, *, items: Sequence[discord.ui.Item]) -> None:
        self.container = discord.ui.Container(*items, accent_color=self.embed_color)
        self.clear_items()
        self.add_item(self.container)

    def _sync_buttons(self) -> None:
        inactive = self._disabled or self._deleted
        for button in (
            self.join_button,
            self.leave_button,
            self.view_roster_button,
            self.team_roster_button,
            self.schedule_button,
            self.overview_button,
            self.rotation_info_button,
        ):
            button.disabled = inactive

        self.team_select.disabled = inactive
        self.team_select.sync_options(
            teams=self.summary.teams,
            status=self.summary.rotation.status,
            selected_team_id=self.inspected_team_id,
        )
        self.roster_character_select.disabled = inactive
        if (
            self.mode == "roster"
            and self.roster_page is not None
            and self.roster_page.total_count > 0
            and self.roster_page.entries
        ):
            self.roster_character_select.sync_entries(
                entries=build_rotation_roster_entries(
                    entries=self.roster_page.entries,
                    display_names=self.display_names,
                ),
                start_index=max(0, self.page) * max(1, self.page_size) + 1,
            )
        else:
            self.roster_character_select.sync_entries(entries=(), start_index=1)

        if inactive:
            self.prev_button.disabled = True
            self.next_button.disabled = True
            return
        self.prev_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= self.total_pages - 1

    async def _resolve_names_for_ids(
        self,
        *,
        ctx: GuildContext,
        user_ids: Sequence[int],
    ) -> None:
        if not user_ids:
            return
        resolved = await resolve_display_names(
            guild=ctx.guild,
            bot=ctx.bot,
            user_ids=tuple(dict.fromkeys(user_ids)),
            existing=self.display_names,
        )
        self.display_names.update(resolved)

    def _is_inactive(self) -> bool:
        return self._deleted or self._disabled or self.is_finished()

    async def _handle_view_error(
        self,
        *,
        interaction: discord.Interaction,
        err: Exception,
        server_id: int,
        action_description: str,
        locked: bool,
        deferred_mode: DeferredNoticeMode = DeferredNoticeMode.MESSAGE_UPDATE,
        suppress_error_notice: bool = False,
    ) -> None:
        """Routes missing-rotation, service, and unexpected errors based on lock and defer mode."""
        if isinstance(err, RotationV2ServiceError):
            if err.code is RotationV2ErrorCode.ROTATION_NOT_FOUND:
                if locked:
                    await self._mark_rotation_missing_locked(
                        interaction=interaction,
                        deferred_mode=deferred_mode,
                    )
                else:
                    await self.handle_rotation_missing(
                        interaction,
                        deferred_mode=deferred_mode,
                    )
                return
            if suppress_error_notice:
                return
            message = format_rotation_v2_error_message(error=err)
        else:
            logger.error(
                "Failed to %s %s in server %s",
                action_description,
                self.rotation_id,
                server_id,
                exc_info=err,
            )
            if suppress_error_notice:
                return
            message = sanitize_db_error_message(err=err, fallback=GENERIC_ERROR)

        # EPHEMERAL_THINKING must edit the original deferred response instead of sending a follow-up.
        if deferred_mode is DeferredNoticeMode.EPHEMERAL_THINKING:
            await edit_ephemeral_deferred_error(interaction=interaction, message=message)
        else:
            await send_ephemeral_notice(interaction=interaction, message=message)

    async def _handle_membership_action(
        self,
        *,
        interaction: discord.Interaction,
        action: _MembershipAction,
    ) -> None:
        ctx = self.sync_guild_context(interaction=interaction)
        mutation = join_rotation if action == "join" else leave_rotation
        try:
            actor = await resolve_rotation_actor(server_id=ctx.guild_id, user=interaction.user)
            result = await mutation(
                server_id=ctx.guild_id,
                actor=actor,
                rotation=RotationRef.by_id(self.rotation_id),
                now_utc=ctx.curr_time,
                membership=build_interaction_membership_snapshot(
                    guild=ctx.guild,
                    server_id=ctx.guild_id,
                    user=interaction.user,
                ),
                dispatcher=resolve_rotation_v2_dispatcher(dispatcher=self.dispatcher),
            )
        except Exception as err:
            await self._handle_view_error(
                interaction=interaction,
                err=err,
                server_id=ctx.guild_id,
                action_description=f"{action} rotation",
                locked=False,
            )
            return

        # Keep role sync and card refresh outside the mutation try/except so a refresh
        # failure still delivers the user's membership confirmation.
        if isinstance(result, JoinRotationResult):
            warnings = await run_optional_role_sync_callback(
                callback=self.on_member_joined,
                interaction=interaction,
                result=result,
                label="info view member joined",
            )
            confirmation = format_rotation_joined_message(result=result, role_warnings=warnings)
        else:
            warnings = await run_optional_role_sync_callback(
                callback=self.on_member_left,
                interaction=interaction,
                result=result,
                label="info view member left",
            )
            confirmation = format_rotation_left_message(result=result, role_warnings=warnings)

        refreshed = await self.refresh_from_interaction(
            interaction=interaction,
            suppress_error_notice=True,
        )
        if refreshed:
            await send_ephemeral_notice(interaction=interaction, message=confirmation)
        elif not self._deleted:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_rotation_display_update_failed_message(confirmation=confirmation, changed=True),
            )

    async def _load_overview_locked(self, *, ctx: GuildContext, viewer_user_id: int) -> bool:
        """Reloads Overview mode data under `_update_lock`; returns False if the view became inactive."""
        summary = await get_rotation_view(
            server_id=ctx.guild_id,
            rotation=RotationRef.by_id(self.rotation_id),
            viewer_user_id=viewer_user_id,
            now_utc=ctx.curr_time,
        )
        if self._is_inactive():
            return False
        await self._resolve_names_for_ids(
            ctx=ctx,
            user_ids=collect_summary_display_user_ids(summary=summary),
        )
        if self._is_inactive():
            return False
        self.set_summary_data(summary=summary)
        return True

    async def _load_team_locked(
        self,
        *,
        ctx: GuildContext,
        team_id: UUID,
        viewer_user_id: int,
    ) -> tuple[bool, bool]:
        """Reloads Team Inspector data under `_update_lock`; returns `(updated, team_missing)`."""
        summary = await get_rotation_view(
            server_id=ctx.guild_id,
            rotation=RotationRef.by_id(self.rotation_id),
            viewer_user_id=viewer_user_id,
            now_utc=ctx.curr_time,
        )
        if self._is_inactive():
            return False, False
        target_team = next((team for team in summary.teams if team.team_id == team_id), None)
        team_missing = target_team is None
        # Fall back to Overview when the selected team was deleted or the rotation fits inline.
        if target_team is None or summary.slot_count <= MAX_ROTATION_INLINE_SLOTS:
            await self._resolve_names_for_ids(
                ctx=ctx,
                user_ids=collect_summary_display_user_ids(summary=summary),
            )
            if self._is_inactive():
                return False, False
            self.set_summary_data(summary=summary)
            return True, team_missing

        await self._resolve_names_for_ids(
            ctx=ctx,
            user_ids=collect_summary_display_user_ids(summary=summary, team_id=target_team.team_id),
        )
        if self._is_inactive():
            return False, False
        self.set_team_inspector_data(summary=summary, team_id=target_team.team_id)
        return True, False

    async def _load_roster_locked(
        self,
        *,
        ctx: GuildContext,
        target_page: int,
        viewer_user_id: int,
    ) -> bool:
        """Reloads paginated Roster mode data under `_update_lock`; returns False if the view became inactive."""
        summary, roster_page = await asyncio.gather(
            get_rotation_view(
                server_id=ctx.guild_id,
                rotation=RotationRef.by_id(self.rotation_id),
                viewer_user_id=viewer_user_id,
                now_utc=ctx.curr_time,
            ),
            list_rotation_roster_page(
                server_id=ctx.guild_id,
                rotation=RotationRef.by_id(self.rotation_id),
                page=target_page,
                page_size=self.page_size,
            ),
        )
        if self._is_inactive():
            return False
        await self._resolve_names_for_ids(
            ctx=ctx,
            user_ids=tuple(entry.user_id for entry in roster_page.entries),
        )
        if self._is_inactive():
            return False
        self.set_roster_page_data(summary=summary, roster_page=roster_page)
        return True

    async def _return_to_overview(self, *, interaction: discord.Interaction) -> None:
        async with self._update_lock:
            if self._is_inactive():
                return
            ctx = self.sync_guild_context(interaction=interaction)
            try:
                updated = await self._load_overview_locked(ctx=ctx, viewer_user_id=interaction.user.id)
            except Exception as err:
                await self._handle_view_error(
                    interaction=interaction,
                    err=err,
                    server_id=ctx.guild_id,
                    action_description="return to overview for rotation",
                    locked=True,
                )
                return

            if not updated:
                return
            await edit_view_from_interaction(interaction=interaction, view=self)

    async def _inspect_team(self, *, interaction: discord.Interaction, team_id: UUID) -> None:
        async with self._update_lock:
            if self._is_inactive():
                return
            ctx = self.sync_guild_context(interaction=interaction)
            try:
                updated, team_missing = await self._load_team_locked(
                    ctx=ctx,
                    team_id=team_id,
                    viewer_user_id=interaction.user.id,
                )
            except Exception as err:
                await self._handle_view_error(
                    interaction=interaction,
                    err=err,
                    server_id=ctx.guild_id,
                    action_description="load team inspector for rotation",
                    locked=True,
                )
                return

            if not updated:
                return
            await edit_view_from_interaction(interaction=interaction, view=self)
            if team_missing:
                await send_ephemeral_notice(
                    interaction=interaction,
                    message="That team no longer exists in this rotation.",
                )

    async def _paginate_roster(self, *, interaction: discord.Interaction, delta: int) -> None:
        # Compute target_page inside _update_lock so rapid clicks advance sequentially instead of duplicating.
        async with self._update_lock:
            if self._is_inactive() or self.mode != "roster":
                return
            target_page = max(0, min(self.page + delta, self.total_pages - 1))
            if target_page == self.page:
                return
            ctx = self.sync_guild_context(interaction=interaction)
            try:
                updated = await self._load_roster_locked(
                    ctx=ctx,
                    target_page=target_page,
                    viewer_user_id=self.author_id,
                )
            except Exception as err:
                await self._handle_view_error(
                    interaction=interaction,
                    err=err,
                    server_id=ctx.guild_id,
                    action_description="load roster for rotation",
                    locked=True,
                )
                return

            if not updated:
                return
            await safe_edit_view_from_interaction(
                interaction=interaction,
                view=self,
                context_label="rotation info",
            )

    async def _open_roster_page(self, *, interaction: discord.Interaction, target_page: int) -> None:
        async with self._update_lock:
            if self._is_inactive():
                return
            ctx = self.sync_guild_context(interaction=interaction)
            try:
                updated = await self._load_roster_locked(
                    ctx=ctx,
                    target_page=target_page,
                    viewer_user_id=interaction.user.id,
                )
            except Exception as err:
                await self._handle_view_error(
                    interaction=interaction,
                    err=err,
                    server_id=ctx.guild_id,
                    action_description="load roster for rotation",
                    locked=True,
                )
                return

            if not updated:
                return
            await edit_view_from_interaction(interaction=interaction, view=self)

    async def _open_schedule_preview(self, *, interaction: discord.Interaction) -> None:
        # _RotationViewScheduleButton defers with EPHEMERAL_THINKING, so every error and final
        # response must edit the original deferred ephemeral message.
        ctx = self.sync_guild_context(interaction=interaction)
        viewer_tz: str | None = None
        try:
            settings_snapshot = await load_user_settings(
                user=interaction.user.id,
                use_cache=True,
                curr_time=ctx.curr_time,
            )
            viewer_tz = settings_snapshot.timezone_info.iana if settings_snapshot.timezone_info is not None else None
        except Exception:
            logger.debug(
                "Falling back to UTC timezone for schedule preview (user %s)",
                interaction.user.id,
                exc_info=True,
            )

        team_ref = TeamRef.by_id(self.inspected_team_id) if self.inspected_team_id is not None else None
        try:
            schedule = await fetch_schedule_with_team_fallback(
                server_id=ctx.guild_id,
                rotation_id=self.rotation_id,
                team_ref=team_ref,
                now_utc=ctx.curr_time,
            )
        except Exception as err:
            await self._handle_view_error(
                interaction=interaction,
                err=err,
                server_id=ctx.guild_id,
                action_description="load schedule preview for rotation",
                locked=False,
                deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
            )
            return

        # Do not pass self.display_names here: it caches Discord display names, whereas
        # schedule labels must prefer each player's primary character name first.
        await send_ephemeral_schedule_view(
            interaction=interaction,
            ctx=ctx,
            schedule=schedule,
            embed_color=self.embed_color,
            timezone=viewer_tz,
        )

    async def _load_active_mode_data(self, *, ctx: GuildContext, target_page: int | None = None) -> bool:
        if self.mode == "info" and target_page is None:
            return await self._load_overview_locked(ctx=ctx, viewer_user_id=self.author_id)

        if self.mode == "team" and target_page is None and self.inspected_team_id is not None:
            updated, _ = await self._load_team_locked(
                ctx=ctx,
                team_id=self.inspected_team_id,
                viewer_user_id=self.author_id,
            )
            return updated

        requested_page = self.page if target_page is None else target_page
        return await self._load_roster_locked(
            ctx=ctx,
            target_page=requested_page,
            viewer_user_id=self.author_id,
        )

    async def _safe_edit_view(self) -> None:
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="rotation info",
        )

    async def _mark_rotation_missing_locked(
        self,
        *,
        interaction: discord.Interaction,
        deferred_mode: DeferredNoticeMode = DeferredNoticeMode.NONE,
    ) -> None:
        effective_mode = (
            deferred_mode
            if deferred_mode is not DeferredNoticeMode.NONE
            else get_interaction_deferred_mode(interaction=interaction)
        )
        already_deleted = self._deleted
        if not already_deleted:
            self._capture_message(interaction=interaction)
            self.stop()
            self.render_deleted_layout()
        await send_deferred_ephemeral_notice(
            interaction=interaction,
            message=ROTATION_NO_LONGER_EXISTS_ERROR,
            deferred_mode=effective_mode,
        )
        if already_deleted:
            return
        # Prefer editing via the active interaction when deferred for MESSAGE_UPDATE so
        # ephemeral cards with self.interaction=None or a stale token still disable controls.
        is_done = getattr(interaction.response, "is_done", None)
        if effective_mode is DeferredNoticeMode.MESSAGE_UPDATE and callable(is_done) and is_done() is True:
            await safe_edit_view_from_interaction(
                interaction=interaction,
                view=self,
                context_label="rotation info",
            )
            return
        await self._safe_edit_view()

    def set_summary_data(self, *, summary: RotationSummary) -> None:
        """Switches to Overview mode using `summary` and re-renders."""
        self.summary = summary
        self.mode = "info"
        self.inspected_team_id = None
        self._sync_buttons()
        self.render_info_layout()

    def set_team_inspector_data(self, *, summary: RotationSummary, team_id: UUID) -> None:
        """Switches to Single-Team Inspector mode for `team_id` and re-renders."""
        self.summary = summary
        self.mode = "team"
        self.inspected_team_id = team_id
        self._sync_buttons()
        self.render_team_inspector_layout()

    def set_roster_page_data(
        self,
        *,
        summary: RotationSummary,
        roster_page: RotationRosterPageResult,
    ) -> None:
        """Switches to Roster mode showing `roster_page` and re-renders."""
        self.summary = summary
        self.roster_page = roster_page
        self.mode = "roster"
        self.page_size = roster_page.page_size
        self.total_pages = roster_page.total_pages
        self.page = roster_page.page
        self._sync_buttons()
        self.render_roster_layout()

    def render_active_layout(self) -> None:
        """Re-renders whichever mode (`info`, `team`, or `roster`) is currently active."""
        if self.mode == "roster" and self.roster_page is not None:
            self.render_roster_layout()
            return
        if self.mode == "team" and self.inspected_team_id is not None:
            self.render_team_inspector_layout()
            return
        self.render_info_layout()

    def render_info_layout(self) -> None:
        """Builds and mounts the Overview mode layout container."""
        header_text, channel_text, leaders_text, teams_text = build_rotation_info_sections(
            summary=self.summary,
            display_names=self.display_names,
            guild=self.guild,
            known_role_id=self._known_role_id,
        )
        container_items: list[discord.ui.Item] = [
            discord.ui.TextDisplay(header_text),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
        ]
        if channel_text is not None:
            container_items.append(discord.ui.TextDisplay(channel_text))
        container_items.extend(
            (
                discord.ui.TextDisplay(leaders_text),
                discord.ui.TextDisplay(teams_text),
            )
        )
        if self._should_show_team_select():
            container_items.append(discord.ui.ActionRow(self.team_select))
        container_items.extend(
            (
                discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
                self._build_active_action_row(),
            )
        )
        self._mount_container(items=container_items)

    def render_team_inspector_layout(self) -> None:
        """Builds and mounts the Single-Team Inspector mode layout container."""
        inspected_team = next(
            (team for team in self.summary.teams if team.team_id == self.inspected_team_id),
            None,
        )
        if inspected_team is None:
            self.set_summary_data(summary=self.summary)
            return

        header_text, team_text = build_rotation_team_inspector_sections(
            summary=self.summary,
            team=inspected_team,
            slots=inspected_team.slots,
            display_names=self.display_names,
            guild=self.guild,
            known_role_id=self._known_role_id,
        )
        container_items: list[discord.ui.Item] = [
            discord.ui.TextDisplay(header_text),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay(team_text),
        ]
        if self._should_show_team_select():
            container_items.append(discord.ui.ActionRow(self.team_select))
        container_items.extend(
            (
                discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
                self._build_active_action_row(),
            )
        )
        self._mount_container(items=container_items)

    def render_roster_layout(self) -> None:
        """Builds and mounts the paginated Roster mode layout container."""
        if self.roster_page is None:
            raise RuntimeError("roster_page is required to render roster layout")
        header_text = format_rotation_info_header(
            summary=self.summary,
            guild=self.guild,
            known_role_id=self._known_role_id,
        )
        roster_entries = (
            build_rotation_roster_entries(
                entries=self.roster_page.entries,
                display_names=self.display_names,
            )
            if self.roster_page.total_count > 0 and self.roster_page.entries
            else ()
        )
        roster_text = format_rotation_members_roster(
            page_result=self.roster_page,
            display_names=self.display_names,
            roster_entries=roster_entries,
        )
        action_rows: list[discord.ui.ActionRow] = []
        if self.roster_character_select.has_options:
            action_rows.append(discord.ui.ActionRow(self.roster_character_select))
        action_rows.append(self._build_active_action_row())

        extra_footer_lines = (
            (CLASSICRANK_LIST_SOURCE_FOOTER,) if has_character_roster_details(entries=roster_entries) else ()
        )
        items = build_paginated_card_items(
            header_text=header_text,
            body_text=roster_text,
            page=self.page,
            total_pages=self.total_pages,
            total_count=self.roster_page.total_count,
            singular="member",
            plural="members",
            action_rows=action_rows,
            show_footer_when_empty=True,
            extra_footer_lines=extra_footer_lines,
        )
        self._mount_container(items=items)

    def render_deleted_layout(self, *, body: str | None = None) -> None:
        """Replaces the card with a terminal deleted notice and disables all controls."""
        self._deleted = True
        self._disabled = True
        self._sync_buttons()
        resolved_body = body or f"Rotation `{self.summary.rotation.alias}` was deleted."
        self._mount_container(
            items=(
                discord.ui.TextDisplay(f"## Rotation Deleted\n{resolved_body}"),
                discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
                self._build_active_action_row(),
            )
        )

    async def refresh_from_interaction(
        self,
        *,
        interaction: discord.Interaction,
        target_page: int | None = None,
        suppress_error_notice: bool = False,
    ) -> bool:
        """Reloads the active view mode from the database and edits the Discord message in place."""
        async with self._update_lock:
            if self._is_inactive():
                return False
            self._capture_message(interaction=interaction)
            ctx = self.sync_guild_context(interaction=interaction)
            try:
                updated = await self._load_active_mode_data(ctx=ctx, target_page=target_page)
            except Exception as err:
                await self._handle_view_error(
                    interaction=interaction,
                    err=err,
                    server_id=ctx.guild_id,
                    action_description="refresh rotation v2 card",
                    locked=True,
                    suppress_error_notice=suppress_error_notice,
                )
                return False

            if not updated:
                return False
            return await safe_edit_view_from_interaction(
                interaction=interaction,
                view=self,
                context_label="rotation info",
            )

    async def handle_rotation_missing(
        self,
        interaction: discord.Interaction,
        *,
        deferred_mode: DeferredNoticeMode = DeferredNoticeMode.NONE,
    ) -> None:
        """Stops the view, marks the card deleted, and notifies the clicker ephemerally."""
        async with self._update_lock:
            await self._mark_rotation_missing_locked(
                interaction=interaction,
                deferred_mode=deferred_mode,
            )

    async def reset_roster_selection(self) -> None:
        """Clears the selected roster character dropdown option without changing the active page."""
        async with self._update_lock:
            if self._is_inactive() or self.mode != "roster":
                return
            await self._safe_edit_view()

    def disable_all(self) -> None:
        """Disables all interactive controls on the card."""
        self._disabled = True
        self._sync_buttons()

    async def on_timeout(self) -> None:
        """Disables all controls when the view times out."""
        async with self._update_lock:
            self.disable_all()
            if not self._deleted:
                self.render_active_layout()
            await self._safe_edit_view()
