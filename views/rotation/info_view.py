import logging
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Literal, Self
from uuid import UUID

import discord

from data.rotation.constants import MAX_ROTATION_TEAMS, RotationStatus
from data.rotation.models import Rotation
from data.rotation.types import (
    RotationMembersPage,
    RotationSlotSummary,
    RotationSummary,
    RotationTeamSummary,
)
from services.classicrank.constants import CLASSICRANK_LIST_SOURCE_FOOTER
from services.context import GuildContext
from services.rotation.errors import RotationError, RotationErrorCode
from services.rotation.members import (
    join_server_rotation,
    leave_server_rotation,
    load_rotation_members_page,
)
from services.rotation.rotations import build_rotation_summary, load_rotation_info_card
from services.rotation.slots import load_rotation_team_inspector
from services.rotation.types import (
    RotationId,
    RotationRef,
    RotationRosterMemberEntry,
    RotationTeamInspectorData,
)
from utils.constants import GENERIC_ERROR
from utils.interactions import (
    DeferredNoticeMode,
    send_deferred_ephemeral_notice,
    send_ephemeral_notice,
)
from utils.user import resolve_display_names
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    ViewContext,
    ViewContextMixin,
    build_paginated_card_items,
    defer_and_authorize_caller_interaction,
    defer_and_authorize_guild_user_interaction,
    edit_view_from_interaction,
    format_select_option_text,
    safe_edit_layout_view,
    sanitize_db_error_message,
)
from views.roster import has_character_roster_details
from views.rotation.formatting.cards import (
    build_rotation_info_sections,
    build_rotation_roster_entries,
    build_rotation_team_inspector_sections,
    format_rotation_info_header,
    format_rotation_members_roster,
    format_rotation_team_status_summary,
)
from views.rotation.formatting.common import (
    MAX_ROTATION_INLINE_SLOTS,
    ROTATION_MEMBERS_PAGE_SIZE,
    ROTATION_NO_LONGER_EXISTS_ERROR,
    ROTATION_VIEW_TIMEOUT_SECONDS,
)
from views.rotation.formatting.errors import format_rotation_error_message
from views.rotation.formatting.notices import (
    format_rotation_joined_message,
    format_rotation_left_message,
)
from views.user_characters.character_view import CharacterRosterSelect

logger = logging.getLogger(__name__)

RotationInfoViewMode = Literal["info", "team", "roster"]


def _build_team_select_options(
    *,
    teams: Sequence[RotationTeamSummary],
    status: RotationStatus,
    selected_team_id: UUID | None,
) -> list[discord.SelectOption]:
    """Builds up to 25 SelectOptions ordered by `team.sort_order ASC` for the team inspector."""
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


class _RotationJoinButton(discord.ui.Button["RotationInfoView"]):
    def __init__(self) -> None:
        super().__init__(label="Join", style=discord.ButtonStyle.success)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        # Any non-restricted guild member can click Join, so defer as a message update first.
        if not await defer_and_authorize_guild_user_interaction(interaction=interaction):
            return

        ctx = view.sync_guild_context(interaction=interaction)
        try:
            result = await join_server_rotation(
                ctx=ctx,
                actor=interaction.user,
                rotation=RotationRef.by_id(view.rotation_id),
            )
        except RotationError as err:
            if err.code is RotationErrorCode.ROTATION_NOT_FOUND:
                await view.handle_rotation_missing(interaction)
                return
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_rotation_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to join rotation on card %s in server %s", view.rotation_id, ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        # Only send the confirmation if the card refresh succeeded (otherwise refresh already notified the user).
        refreshed = await view.refresh_from_interaction(interaction=interaction)
        if refreshed:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_rotation_joined_message(result=result),
            )


class _RotationViewRosterButton(discord.ui.Button["RotationInfoView"]):
    def __init__(self) -> None:
        super().__init__(label="View Roster", style=discord.ButtonStyle.primary)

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

        ctx = view.sync_guild_context(interaction=interaction)
        try:
            data = await load_rotation_members_page(
                ctx=ctx,
                rotation=RotationRef.by_id(view.rotation_id),
                page=0,
                page_size=view.page_size,
                existing_display_names=view.display_names,
            )
        except RotationError as err:
            if err.code is RotationErrorCode.ROTATION_NOT_FOUND:
                await view.handle_rotation_missing(interaction)
                return
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_rotation_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to load rotation roster on card %s in server %s", view.rotation_id, ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        view.display_names.update(data.display_names)
        view.set_roster_page_data(
            summary=data.summary,
            members_page=data.page,
            entries=data.entries,
        )
        await edit_view_from_interaction(interaction=interaction, view=view)


class _RotationLeaveButton(discord.ui.Button["RotationInfoView"]):
    def __init__(self) -> None:
        super().__init__(label="Leave", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        if not await defer_and_authorize_guild_user_interaction(interaction=interaction):
            return

        ctx = view.sync_guild_context(interaction=interaction)
        try:
            result = await leave_server_rotation(
                ctx=ctx,
                actor=interaction.user,
                rotation=RotationRef.by_id(view.rotation_id),
            )
        except RotationError as err:
            if err.code is RotationErrorCode.ROTATION_NOT_FOUND:
                await view.handle_rotation_missing(interaction)
                return
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_rotation_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to leave rotation on card %s in server %s", view.rotation_id, ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        # Only send the confirmation if the card refresh succeeded (otherwise refresh already notified the user).
        refreshed = await view.refresh_from_interaction(interaction=interaction)
        if refreshed:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_rotation_left_message(result=result),
            )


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

        target_page = max(0, min(view.page + self.delta, view.total_pages - 1))
        if target_page == view.page:
            return

        await view.refresh_from_interaction(
            interaction=interaction,
            target_page=target_page,
        )


class _RotationReturnToInfoButton(discord.ui.Button["RotationInfoView"]):
    def __init__(self) -> None:
        super().__init__(label="Rotation info", style=discord.ButtonStyle.primary)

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

        ctx = view.sync_guild_context(interaction=interaction)
        try:
            data = await load_rotation_info_card(
                ctx=ctx,
                rotation=RotationRef.by_id(view.rotation_id),
                existing_display_names=view.display_names,
            )
        except RotationError as err:
            if err.code is RotationErrorCode.ROTATION_NOT_FOUND:
                await view.handle_rotation_missing(interaction)
                return
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_rotation_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception(
                "Failed to return to rotation info on card %s in server %s",
                view.rotation_id,
                ctx.guild_id,
            )
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        view.display_names.update(data.display_names)
        view.set_summary_data(summary=data.summary)
        await edit_view_from_interaction(interaction=interaction, view=view)


class _RotationOverviewButton(discord.ui.Button["RotationInfoView"]):
    def __init__(self) -> None:
        super().__init__(label="All Teams", style=discord.ButtonStyle.secondary)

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

        ctx = view.sync_guild_context(interaction=interaction)
        try:
            data = await load_rotation_info_card(
                ctx=ctx,
                rotation=RotationRef.by_id(view.rotation_id),
                existing_display_names=view.display_names,
            )
        except RotationError as err:
            if err.code is RotationErrorCode.ROTATION_NOT_FOUND:
                await view.handle_rotation_missing(interaction)
                return
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_rotation_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception(
                "Failed to return to rotation overview on card %s in server %s",
                view.rotation_id,
                ctx.guild_id,
            )
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        view.display_names.update(data.display_names)
        view.set_summary_data(summary=data.summary)
        await edit_view_from_interaction(interaction=interaction, view=view)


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
        """Refreshes dropdown options and marks the inspected team as default."""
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
        selected_raw = self.values[0]
        ctx = view.sync_guild_context(interaction=interaction)

        try:
            data = await load_rotation_team_inspector(
                ctx=ctx,
                rotation=RotationRef.by_id(view.rotation_id),
                team_id=selected_raw,
                existing_display_names=view.display_names,
            )
        except RotationError as err:
            if err.code is RotationErrorCode.ROTATION_NOT_FOUND:
                await view.handle_rotation_missing(interaction)
                return
            if err.code is RotationErrorCode.TEAM_NOT_FOUND:
                # Team was deleted concurrently: refresh the card back to Overview mode and notify the caller.
                await view._handle_missing_inspected_team(interaction=interaction, team_error=err)
                return
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_rotation_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception(
                "Failed to load team inspector on card %s in server %s",
                view.rotation_id,
                ctx.guild_id,
            )
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        view._apply_team_inspector_data(data=data)
        await edit_view_from_interaction(interaction=interaction, view=view)


class RotationInfoView(ViewContextMixin, discord.ui.LayoutView):
    """Live-refreshing rotation card keyed by `rotation.id` supporting Info, Team Inspector, and Roster modes."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        summary: RotationSummary,
        display_names: Mapping[str, str] | None = None,
        members_page: RotationMembersPage | None = None,
        roster_entries: Sequence[RotationRosterMemberEntry] = (),
        inspected_team_id: UUID | None = None,
        inspected_slots: Sequence[RotationSlotSummary] = (),
        mode: RotationInfoViewMode = "info",
        page_size: int = ROTATION_MEMBERS_PAGE_SIZE,
        known_role_id: int | None = None,
        is_ephemeral: bool = False,
        interaction: discord.Interaction | None = None,
        timeout: float = ROTATION_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        if isinstance(page_size, bool) or page_size <= 0:
            raise ValueError("page_size must be a positive integer")
        if mode == "roster" and members_page is None:
            raise ValueError("members_page is required when mode='roster'")
        if mode == "team":
            if inspected_team_id is None:
                raise ValueError("inspected_team_id is required when mode='team'")
            if not any(team.team_id == inspected_team_id for team in summary.teams):
                raise ValueError("inspected_team_id must match a team in summary.teams")

        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.rotation_id: RotationId = summary.rotation_id
        self.summary = summary
        self.members_page = members_page
        self.roster_entries: tuple[RotationRosterMemberEntry, ...] = tuple(roster_entries)
        self.inspected_team_id: UUID | None = inspected_team_id if mode == "team" else None
        self.inspected_slots: tuple[RotationSlotSummary, ...] = tuple(inspected_slots) if mode == "team" else ()
        self.display_names: dict[str, str] = dict(display_names) if display_names is not None else {}
        self.mode: RotationInfoViewMode = mode
        self._known_role_id = known_role_id
        self.is_ephemeral = is_ephemeral
        self.interaction = interaction
        self.page_size = members_page.page_size if members_page is not None else page_size
        self.total_pages = members_page.total_pages if members_page is not None else 1
        self.page = members_page.page if members_page is not None else 0
        self.message: discord.Message | None = None
        self._disabled = False
        self._deleted = False

        self.join_button = _RotationJoinButton()
        self.view_roster_button = _RotationViewRosterButton()
        self.leave_button = _RotationLeaveButton()
        self.overview_button = _RotationOverviewButton()
        self.team_select = _RotationTeamInspectorSelect(
            teams=summary.teams,
            status=summary.status,
            selected_team_id=self.inspected_team_id,
        )

        self.prev_button = _RotationRosterPaginationButton(label="◀ Previous", delta=-1)
        self.rotation_info_button = _RotationReturnToInfoButton()
        self.next_button = _RotationRosterPaginationButton(label="Next ▶", delta=1)
        self.roster_character_select = CharacterRosterSelect(
            on_capture_message=lambda interaction: self._capture_message(interaction=interaction),
            on_reset_selection=self.reset_roster_selection,
        )

        self.container: discord.ui.Container
        self._sync_buttons()
        self.render_active_layout()

    @classmethod
    async def from_rotation(
        cls,
        *,
        view_ctx: ViewContext,
        rotation: Rotation,
        fallback_user: discord.abc.User | None = None,
        is_ephemeral: bool = False,
        interaction: discord.Interaction | None = None,
        timeout: float = ROTATION_VIEW_TIMEOUT_SECONDS,
    ) -> Self:
        """Constructs a `RotationInfoView` directly from a freshly created `Rotation` model."""
        summary = build_rotation_summary(rotation=rotation)
        seed_names: dict[str, str] = {}
        raw_display = getattr(fallback_user, "display_name", None) if fallback_user is not None else None
        if fallback_user is not None and isinstance(raw_display, str) and raw_display.strip():
            seed_names[str(fallback_user.id)] = raw_display.strip()

        user_ids: list[int] = list(summary.leader_ids)
        if summary.slot_count <= MAX_ROTATION_INLINE_SLOTS:
            for team in summary.teams:
                for slot in team.slots:
                    if slot.seeded_user_id is not None:
                        user_ids.append(slot.seeded_user_id)
                    if slot.active_user_id is not None:
                        user_ids.append(slot.active_user_id)

        resolved = await resolve_display_names(
            guild=view_ctx.guild,
            bot=view_ctx.bot,
            user_ids=tuple(dict.fromkeys(user_ids)),
            existing=seed_names,
        )
        return cls(
            view_ctx=view_ctx,
            summary=summary,
            display_names=resolved,
            known_role_id=rotation.party.role_id,
            is_ephemeral=is_ephemeral,
            interaction=interaction,
            timeout=timeout,
        )

    def _capture_message(self, *, interaction: discord.Interaction) -> None:
        if not self.is_ephemeral and self.message is None and interaction.message is not None:
            self.message = interaction.message

    def _sync_buttons(self) -> None:
        inactive = self._disabled or self._deleted
        for button in (
            self.join_button,
            self.view_roster_button,
            self.leave_button,
            self.overview_button,
            self.rotation_info_button,
        ):
            button.disabled = inactive

        self.team_select.disabled = inactive
        self.team_select.sync_options(
            teams=self.summary.teams,
            status=self.summary.status,
            selected_team_id=self.inspected_team_id,
        )
        self.roster_character_select.disabled = inactive
        if (
            self.mode == "roster"
            and self.members_page is not None
            and self.members_page.total_count > 0
            and self.roster_entries
        ):
            self.roster_character_select.sync_entries(
                entries=build_rotation_roster_entries(entries=self.roster_entries),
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

    def _should_show_team_select(self) -> bool:
        return self.summary.slot_count > MAX_ROTATION_INLINE_SLOTS and len(self.team_select.options) > 0

    def _build_active_action_row(self) -> discord.ui.ActionRow:
        if self.mode == "info":
            return discord.ui.ActionRow(
                self.join_button,
                self.view_roster_button,
                self.leave_button,
            )
        if self.mode == "team":
            return discord.ui.ActionRow(
                self.overview_button,
                self.join_button,
                self.view_roster_button,
                self.leave_button,
            )
        if self.total_pages > 1:
            return discord.ui.ActionRow(
                self.prev_button,
                self.rotation_info_button,
                self.next_button,
            )
        return discord.ui.ActionRow(self.rotation_info_button)

    def set_summary_data(self, *, summary: RotationSummary) -> None:
        """Switches the card back to Info mode with fresh summary data."""
        self.mode = "info"
        self._known_role_id = None
        self.summary = summary
        self.inspected_team_id = None
        self.inspected_slots = ()
        self.members_page = None
        self.roster_entries = ()
        self.total_pages = 1
        self.page = 0
        self._sync_buttons()
        self.render_info_layout()

    def set_team_inspector_data(
        self,
        *,
        summary: RotationSummary,
        team: RotationTeamSummary,
        slots: Sequence[RotationSlotSummary],
    ) -> None:
        """Switches the card to Team Inspector mode for the selected team."""
        self.mode = "team"
        self._known_role_id = None
        self.summary = summary
        self.inspected_team_id = team.team_id
        self.inspected_slots = tuple(slots)
        self.members_page = None
        self.roster_entries = ()
        self.total_pages = 1
        self.page = 0
        self._sync_buttons()
        self.render_team_inspector_layout()

    def set_roster_page_data(
        self,
        *,
        summary: RotationSummary,
        members_page: RotationMembersPage,
        entries: Sequence[RotationRosterMemberEntry],
    ) -> None:
        """Switches the card to Roster mode with the loaded member page and character entries."""
        self.mode = "roster"
        self._known_role_id = None
        self.inspected_team_id = None
        self.inspected_slots = ()
        self.members_page = members_page
        self.roster_entries = tuple(entries)
        self.summary = replace(summary, member_count=members_page.total_count)
        self.page_size = members_page.page_size
        self.total_pages = members_page.total_pages
        self.page = members_page.page
        self._sync_buttons()
        self.render_roster_layout()

    def render_active_layout(self) -> None:
        """Re-renders whichever mode (`info`, `team`, or `roster`) is currently active."""
        if self.mode == "roster" and self.members_page is not None:
            self.render_roster_layout()
            return
        if self.mode == "team" and self.inspected_team_id is not None:
            self.render_team_inspector_layout()
            return
        self.render_info_layout()

    def render_info_layout(self) -> None:
        """Builds and mounts the Rotation Info Mode layout container."""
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
        self.container = discord.ui.Container(
            *container_items,
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def render_team_inspector_layout(self) -> None:
        """Builds and mounts the Single-Team Inspector Mode layout container."""
        inspected_team = next(
            (team for team in self.summary.teams if team.team_id == self.inspected_team_id),
            None,
        )
        if inspected_team is None:
            self.mode = "info"
            self.inspected_team_id = None
            self.inspected_slots = ()
            self._sync_buttons()
            self.render_info_layout()
            return

        header_text, team_text = build_rotation_team_inspector_sections(
            summary=self.summary,
            team=inspected_team,
            slots=self.inspected_slots,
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
        self.container = discord.ui.Container(
            *container_items,
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def render_roster_layout(self) -> None:
        """Builds and mounts the paginated Roster Mode layout container."""
        if self.members_page is None:
            raise RuntimeError("members_page is required to render roster layout")
        header_text = format_rotation_info_header(
            summary=self.summary,
            guild=self.guild,
            known_role_id=self._known_role_id,
        )
        roster_entries = (
            build_rotation_roster_entries(entries=self.roster_entries)
            if self.members_page.total_count > 0 and self.roster_entries
            else ()
        )
        roster_text = format_rotation_members_roster(
            page=self.members_page,
            entries=self.roster_entries,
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
            total_count=self.members_page.total_count,
            singular="member",
            plural="members",
            action_rows=action_rows,
            show_footer_when_empty=True,
            extra_footer_lines=extra_footer_lines,
        )
        self.container = discord.ui.Container(
            *items,
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def render_deleted_layout(self, *, body: str | None = None) -> None:
        """Replaces the card with a terminal deleted notice and disables all controls."""
        self._deleted = True
        self._disabled = True
        self._sync_buttons()
        resolved_body = body or f"Rotation `{self.summary.alias}` was deleted."
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(f"## Rotation Deleted\n{resolved_body}"),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            self._build_active_action_row(),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def _apply_team_inspector_data(self, *, data: RotationTeamInspectorData) -> None:
        """Applies loaded inspector data or falls back to inline Overview mode when slots <= 25."""
        self.display_names.update(data.display_names)
        if data.summary.slot_count <= MAX_ROTATION_INLINE_SLOTS:
            # Fall back to inline Overview mode once total configured slots fit inline.
            self.set_summary_data(summary=data.summary)
            return
        self.set_team_inspector_data(
            summary=data.summary,
            team=data.team,
            slots=data.slots,
        )

    async def _handle_missing_inspected_team(
        self,
        *,
        interaction: discord.Interaction,
        team_error: RotationError,
    ) -> None:
        """Refreshes back to Overview mode and notifies the caller when an inspected team was deleted."""
        ctx = self.sync_guild_context(interaction=interaction)
        try:
            info_data = await load_rotation_info_card(
                ctx=ctx,
                rotation=RotationRef.by_id(self.rotation_id),
                existing_display_names=self.display_names,
            )
        except RotationError as err:
            if err.code is RotationErrorCode.ROTATION_NOT_FOUND:
                await self.handle_rotation_missing(interaction)
                return
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_rotation_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception(
                "Failed to reload rotation overview after missing team on card %s in server %s",
                self.rotation_id,
                ctx.guild_id,
            )
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        self.display_names.update(info_data.display_names)
        self.set_summary_data(summary=info_data.summary)
        await edit_view_from_interaction(interaction=interaction, view=self)
        await send_ephemeral_notice(
            interaction=interaction,
            message=format_rotation_error_message(error=team_error),
        )

    async def _load_active_mode_data(
        self,
        *,
        ctx: GuildContext,
        target_page: int | None = None,
    ) -> None:
        if self.mode == "info" and target_page is None:
            info_data = await load_rotation_info_card(
                ctx=ctx,
                rotation=RotationRef.by_id(self.rotation_id),
                existing_display_names=self.display_names,
            )
            self.display_names.update(info_data.display_names)
            self.set_summary_data(summary=info_data.summary)
            return

        if self.mode == "team" and target_page is None and self.inspected_team_id is not None:
            try:
                inspector_data = await load_rotation_team_inspector(
                    ctx=ctx,
                    rotation=RotationRef.by_id(self.rotation_id),
                    team_id=self.inspected_team_id,
                    existing_display_names=self.display_names,
                )
            except RotationError as err:
                if err.code is RotationErrorCode.TEAM_NOT_FOUND:
                    # Inspected team was deleted concurrently: fall back to Overview mode.
                    info_data = await load_rotation_info_card(
                        ctx=ctx,
                        rotation=RotationRef.by_id(self.rotation_id),
                        existing_display_names=self.display_names,
                    )
                    self.display_names.update(info_data.display_names)
                    self.set_summary_data(summary=info_data.summary)
                    return
                raise

            self._apply_team_inspector_data(data=inspector_data)
            return

        requested_page = self.page if target_page is None else target_page
        members_data = await load_rotation_members_page(
            ctx=ctx,
            rotation=RotationRef.by_id(self.rotation_id),
            page=requested_page,
            page_size=self.page_size,
            existing_display_names=self.display_names,
        )
        self.display_names.update(members_data.display_names)
        self.set_roster_page_data(
            summary=members_data.summary,
            members_page=members_data.page,
            entries=members_data.entries,
        )

    async def refresh_from_interaction(
        self,
        *,
        interaction: discord.Interaction,
        target_page: int | None = None,
    ) -> bool:
        """Reloads the active view mode from the database and edits the Discord message in place."""
        self._capture_message(interaction=interaction)
        ctx = self.sync_guild_context(interaction=interaction)

        try:
            await self._load_active_mode_data(ctx=ctx, target_page=target_page)
        except RotationError as err:
            if err.code is RotationErrorCode.ROTATION_NOT_FOUND:
                await self.handle_rotation_missing(interaction)
                return False
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_rotation_error_message(error=err),
            )
            return False
        except Exception as err:
            logger.exception("Failed to refresh rotation card %s in server %s", self.rotation_id, ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return False

        await edit_view_from_interaction(interaction=interaction, view=self)
        return True

    async def handle_rotation_missing(
        self,
        interaction: discord.Interaction,
        *,
        deferred_mode: DeferredNoticeMode = DeferredNoticeMode.NONE,
    ) -> None:
        """Stops the view, marks the card deleted, and notifies the clicker ephemerally."""
        self._capture_message(interaction=interaction)
        self.stop()
        self.render_deleted_layout()
        await send_deferred_ephemeral_notice(
            interaction=interaction,
            message=ROTATION_NO_LONGER_EXISTS_ERROR,
            deferred_mode=deferred_mode,
        )
        await self._safe_edit_view()

    async def _safe_edit_view(self) -> None:
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="rotation info",
        )

    async def reset_roster_selection(self) -> None:
        """Clears the selected roster character dropdown option without changing the active page."""
        if self._disabled or self._deleted or self.mode != "roster":
            return
        await self._safe_edit_view()

    def disable_all(self) -> None:
        """Disables all interactive buttons on the card."""
        self._disabled = True
        self._sync_buttons()

    async def on_timeout(self) -> None:
        """Disables all buttons when the view times out."""
        self.disable_all()
        if not self._deleted:
            self.render_active_layout()
        await self._safe_edit_view()
