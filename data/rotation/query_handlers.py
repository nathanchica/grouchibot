from collections.abc import Iterable
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from data.common.pagination import compute_page_bounds
from data.common.retry import run_read
from data.common.types import SnowflakeInput, UUIDInput
from data.common.validators import CurrTimeInput
from data.rotation.constants import (
    DEFAULT_ROTATION_MEMBERS_PAGE_SIZE,
    DEFAULT_ROTATION_PAGE_SIZE,
    MAX_ROTATION_TEAMS,
    MAX_TEAM_SLOTS,
    RotationStatus,
)
from data.rotation.executors import (
    common as common_executors,
)
from data.rotation.executors import (
    hooks as hook_executors,
)
from data.rotation.executors import (
    overrides as override_executors,
)
from data.rotation.executors import (
    roster as roster_executors,
)
from data.rotation.executors import (
    rotations as rotation_executors,
)
from data.rotation.executors import (
    scheduler as scheduler_executors,
)
from data.rotation.executors import (
    scheduling as scheduling_executors,
)
from data.rotation.executors import (
    teams_slots as team_slot_executors,
)
from data.rotation.models import Rotation, RotationSlot, RotationTeam
from data.rotation.types import (
    ActiveRosterCharacterRef,
    GuildRotationMemberEntry,
    RotationListPage,
    RotationMembersPage,
    RotationSchedulerDueFillRequest,
    RotationSchedulerDueShift,
    RotationSchedulerHorizonCandidate,
    RotationSchedulingSnapshot,
    RotationSlotAutocompleteEntry,
    RotationSlotSummary,
    RotationStickySnapshot,
    RotationSummary,
    RotationTeamAutocompleteEntry,
    RotationTeamInspectorSnapshot,
    RunningRotationRef,
    UserRotationRef,
    UserShiftOverlapConflict,
)
from data.rotation.validators import (
    FindUserShiftOverlapInput,
    GetGuildRotationRosterMembersInput,
    GetRotationInput,
    GetRotationMembersInput,
    GetRotationScheduledHolderIdsInput,
    GetRotationSchedulingSnapshotInput,
    GetRotationsInput,
    GetRotationSlotInput,
    GetRotationSlotsInput,
    GetRotationStickySnapshotInput,
    GetRotationSummaryInput,
    GetRotationTeamInspectorInput,
    GetRotationTeamsInput,
    GetRotationTeamSlotsInput,
    GetRunningRotationsInput,
    GetUserRotationsInput,
    SearchRotationSlotsInput,
    SearchRotationTeamsInput,
)


async def handle_get_rotation(
    *,
    server_id: SnowflakeInput | None = None,
    rotation_id: UUIDInput | None = None,
    alias: str | None = None,
    channel_id: SnowflakeInput | None = None,
) -> Rotation | None:
    """Validates lookup args and fetches a `Rotation` by UUID, `(server_id, alias)`, or `(server_id, channel_id)`."""
    params = GetRotationInput(
        server_id=server_id,
        rotation_id=rotation_id,
        alias=alias,
        channel_id=channel_id,
    )

    async def _read(session: AsyncSession) -> Rotation | None:
        return await rotation_executors.select_rotation(
            session=session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
            alias=params.alias,
            channel_id=params.channel_id,
        )

    return await run_read(_read)


async def handle_get_rotations(
    *,
    server_id: SnowflakeInput,
    page: int = 0,
    page_size: int = DEFAULT_ROTATION_PAGE_SIZE,
    alias_prefix: str = "",
    status: RotationStatus | str | None = None,
) -> RotationListPage:
    """Validates list filters and loads a paginated slice of rotations ordered by `alias`."""
    params = GetRotationsInput(
        server_id=server_id,
        page=page,
        page_size=page_size,
        alias_prefix=alias_prefix,
        status=status,
    )

    if params.alias_prefix is None:
        return RotationListPage(
            entries=(),
            page=0,
            page_size=params.page_size,
            total_count=0,
            total_pages=1,
        )

    async def _read(session: AsyncSession) -> RotationListPage:
        total_count = await rotation_executors.count_rotations(
            session=session,
            server_id=params.server_id,
            alias_prefix=params.alias_prefix,
            status=params.status,
        )
        bounds = compute_page_bounds(
            total_count=total_count,
            page=params.page,
            page_size=params.page_size,
        )
        if bounds.total_count == 0:
            return RotationListPage(
                entries=(),
                page=bounds.page,
                page_size=bounds.page_size,
                total_count=0,
                total_pages=bounds.total_pages,
            )

        entries = await rotation_executors.select_rotations_page(
            session=session,
            server_id=params.server_id,
            offset=bounds.offset,
            limit=bounds.page_size,
            alias_prefix=params.alias_prefix,
            status=params.status,
        )
        return RotationListPage(
            entries=tuple(entries),
            page=bounds.page,
            page_size=bounds.page_size,
            total_count=bounds.total_count,
            total_pages=bounds.total_pages,
        )

    return await run_read(_read)


async def handle_get_rotation_summary(
    *,
    server_id: SnowflakeInput,
    rotation_id: UUIDInput | None = None,
    alias: str | None = None,
    channel_id: SnowflakeInput | None = None,
    member_user_id: SnowflakeInput | None = None,
    as_of_utc: datetime | None = None,
) -> RotationSummary | None:
    """Validates lookup args and returns compact rotation metadata, teams, and roster count."""
    params = GetRotationSummaryInput(
        server_id=server_id,
        rotation_id=rotation_id,
        alias=alias,
        channel_id=channel_id,
        member_user_id=member_user_id,
        as_of_utc=as_of_utc,
    )

    async def _read(session: AsyncSession) -> RotationSummary | None:
        return await rotation_executors.select_rotation_summary(
            session=session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
            alias=params.alias,
            channel_id=params.channel_id,
            member_user_id=params.member_user_id,
            as_of_utc=params.as_of_utc,
        )

    return await run_read(_read)


async def handle_get_rotation_members(
    *,
    server_id: SnowflakeInput,
    rotation_id: UUIDInput | None = None,
    alias: str | None = None,
    channel_id: SnowflakeInput | None = None,
    page: int = 0,
    page_size: int = DEFAULT_ROTATION_MEMBERS_PAGE_SIZE,
    leaders_first: bool = True,
) -> RotationMembersPage | None:
    """Validates lookup/pagination args and returns a paginated slice of rotation roster members."""
    params = GetRotationMembersInput(
        server_id=server_id,
        rotation_id=rotation_id,
        alias=alias,
        channel_id=channel_id,
        page=page,
        page_size=page_size,
        leaders_first=leaders_first,
    )

    async def _read(session: AsyncSession) -> RotationMembersPage | None:
        resolved_rotation_id = await common_executors.resolve_rotation_id(
            session=session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
            alias=params.alias,
            channel_id=params.channel_id,
        )
        if resolved_rotation_id is None:
            return None

        total_count = await roster_executors.count_rotation_members(
            session=session,
            rotation_id=resolved_rotation_id,
        )
        bounds = compute_page_bounds(
            total_count=total_count,
            page=params.page,
            page_size=params.page_size,
        )
        if bounds.total_count == 0:
            return RotationMembersPage(
                members=(),
                page=bounds.page,
                page_size=bounds.page_size,
                total_count=0,
                total_pages=bounds.total_pages,
            )

        members = await roster_executors.select_rotation_members_page(
            session=session,
            rotation_id=resolved_rotation_id,
            offset=bounds.offset,
            limit=bounds.page_size,
            leaders_first=params.leaders_first,
        )
        return RotationMembersPage(
            members=tuple(members),
            page=bounds.page,
            page_size=bounds.page_size,
            total_count=bounds.total_count,
            total_pages=bounds.total_pages,
        )

    return await run_read(_read)


async def handle_get_rotation_teams(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
) -> list[RotationTeam] | None:
    """Validates IDs and returns all ordered teams for a rotation, or `None` if missing."""
    params = GetRotationTeamsInput(rotation_id=rotation_id, server_id=server_id)

    async def _read(session: AsyncSession) -> list[RotationTeam] | None:
        resolved_rotation_id = await common_executors.resolve_rotation_id(
            session=session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
        )
        if resolved_rotation_id is None:
            return None
        return await team_slot_executors.select_rotation_teams(
            session=session,
            rotation_id=resolved_rotation_id,
        )

    return await run_read(_read)


async def handle_get_rotation_team_slots(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    team_id: UUIDInput,
    as_of_utc: datetime | None = None,
) -> list[RotationSlotSummary] | None:
    """Validates IDs and returns ordered slot summaries for one team, or `None` if rotation is missing."""
    params = GetRotationTeamSlotsInput(
        rotation_id=rotation_id,
        server_id=server_id,
        team_id=team_id,
        as_of_utc=as_of_utc,
    )

    async def _read(session: AsyncSession) -> list[RotationSlotSummary] | None:
        resolved_rotation_id = await common_executors.resolve_rotation_id(
            session=session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
        )
        if resolved_rotation_id is None:
            return None
        return await team_slot_executors.select_rotation_team_slots(
            session=session,
            rotation_id=resolved_rotation_id,
            team_id=params.team_id,
            as_of_utc=params.as_of_utc,
        )

    return await run_read(_read)


async def handle_get_rotation_team_inspector(
    *,
    server_id: SnowflakeInput,
    team_id: UUIDInput,
    rotation_id: UUIDInput | None = None,
    alias: str | None = None,
    channel_id: SnowflakeInput | None = None,
    member_user_id: SnowflakeInput | None = None,
    as_of_utc: datetime | None = None,
) -> RotationTeamInspectorSnapshot | None:
    """Validates lookup args and loads summary + verified single-team slots in one read session."""
    params = GetRotationTeamInspectorInput(
        server_id=server_id,
        rotation_id=rotation_id,
        alias=alias,
        channel_id=channel_id,
        team_id=team_id,
        member_user_id=member_user_id,
        as_of_utc=as_of_utc,
    )

    async def _read(session: AsyncSession) -> RotationTeamInspectorSnapshot | None:
        return await team_slot_executors.select_rotation_team_inspector(
            session=session,
            server_id=params.server_id,
            team_id=params.team_id,
            rotation_id=params.rotation_id,
            alias=params.alias,
            channel_id=params.channel_id,
            member_user_id=params.member_user_id,
            as_of_utc=params.as_of_utc,
        )

    return await run_read(_read)


async def handle_get_rotation_slots(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
) -> list[RotationTeam] | None:
    """Validates IDs and returns all teams with eager-loaded slots and priorities, or `None` if missing."""
    params = GetRotationSlotsInput(rotation_id=rotation_id, server_id=server_id)

    async def _read(session: AsyncSession) -> list[RotationTeam] | None:
        resolved_rotation_id = await common_executors.resolve_rotation_id(
            session=session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
        )
        if resolved_rotation_id is None:
            return None
        return await team_slot_executors.select_rotation_slots(
            session=session,
            rotation_id=resolved_rotation_id,
        )

    return await run_read(_read)


async def handle_get_rotation_slot(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
) -> RotationSlot | None:
    """Validates IDs and returns one `RotationSlot` with team and priorities loaded, or `None` if missing."""
    params = GetRotationSlotInput(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
    )

    async def _read(session: AsyncSession) -> RotationSlot | None:
        resolved_rotation_id = await common_executors.resolve_rotation_id(
            session=session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
        )
        if resolved_rotation_id is None:
            return None
        return await team_slot_executors.select_rotation_slot(
            session=session,
            rotation_id=resolved_rotation_id,
            slot_id=params.slot_id,
        )

    return await run_read(_read)


async def handle_search_rotation_teams_autocomplete(
    *,
    server_id: SnowflakeInput,
    channel_id: SnowflakeInput,
    query: str = "",
    limit: int = MAX_ROTATION_TEAMS,
    leader_user_id: SnowflakeInput | None = None,
) -> list[RotationTeamAutocompleteEntry]:
    """Validates args and searches channel-bound rotation teams for autocomplete."""
    params = SearchRotationTeamsInput(
        server_id=server_id,
        channel_id=channel_id,
        query=query,
        limit=limit,
        leader_user_id=leader_user_id,
    )

    async def _read(session: AsyncSession) -> list[RotationTeamAutocompleteEntry]:
        return await team_slot_executors.select_rotation_teams_autocomplete(
            session=session,
            server_id=params.server_id,
            channel_id=params.channel_id,
            query=params.query,
            limit=params.limit,
            leader_user_id=params.leader_user_id,
        )

    return await run_read(_read)


async def handle_search_rotation_slots_autocomplete(
    *,
    server_id: SnowflakeInput,
    channel_id: SnowflakeInput,
    query: str = "",
    limit: int = MAX_TEAM_SLOTS,
    leader_user_id: SnowflakeInput | None = None,
) -> tuple[int, list[RotationSlotAutocompleteEntry]]:
    """Validates args and searches channel-bound rotation slots for autocomplete."""
    params = SearchRotationSlotsInput(
        server_id=server_id,
        channel_id=channel_id,
        query=query,
        limit=limit,
        leader_user_id=leader_user_id,
    )

    async def _read(session: AsyncSession) -> tuple[int, list[RotationSlotAutocompleteEntry]]:
        return await team_slot_executors.select_rotation_slots_autocomplete(
            session=session,
            server_id=params.server_id,
            channel_id=params.channel_id,
            query=params.query,
            limit=params.limit,
            leader_user_id=params.leader_user_id,
        )

    return await run_read(_read)


async def handle_get_rotation_scheduling_snapshot(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    window_start_utc: datetime,
    window_end_utc: datetime,
    history_start_utc: datetime,
    probe_end_utc: datetime,
) -> RotationSchedulingSnapshot | None:
    """Validates window bounds and batch-loads a rotation with shifts, server shifts, and opt-outs."""
    params = GetRotationSchedulingSnapshotInput(
        rotation_id=rotation_id,
        server_id=server_id,
        window_start_utc=window_start_utc,
        window_end_utc=window_end_utc,
        history_start_utc=history_start_utc,
        probe_end_utc=probe_end_utc,
    )

    async def _read(session: AsyncSession) -> RotationSchedulingSnapshot | None:
        # Load the full rotation first; return early if it does not exist in server_id.
        rotation = await rotation_executors.select_rotation(
            session=session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
        )
        if rotation is None:
            return None

        rotation_shifts = await scheduling_executors.select_rotation_shifts_in_window(
            session=session,
            rotation_id=params.rotation_id,
            start_utc=params.history_start_utc,
            end_utc=params.window_end_utc,
        )
        other_running_server_shifts = await scheduling_executors.select_other_running_server_shifts_in_window(
            session=session,
            server_id=params.server_id,
            exclude_rotation_id=params.rotation_id,
            start_utc=params.window_start_utc,
            end_utc=params.probe_end_utc,
        )
        opt_outs = await scheduling_executors.select_rotation_opt_outs_in_window(
            session=session,
            rotation_id=params.rotation_id,
            start_utc=params.window_start_utc,
            end_utc=params.probe_end_utc,
        )
        return RotationSchedulingSnapshot(
            rotation=rotation,
            rotation_shifts=tuple(rotation_shifts),
            other_running_server_shifts=tuple(other_running_server_shifts),
            opt_outs=tuple(opt_outs),
        )

    return await run_read(_read)


async def handle_get_running_rotations_for_server(
    *,
    server_id: SnowflakeInput,
) -> list[RunningRotationRef]:
    """Validates `server_id` and returns running rotations ordered by `started_at` ascending."""
    params = GetRunningRotationsInput(server_id=server_id)

    async def _read(session: AsyncSession) -> list[RunningRotationRef]:
        return await scheduling_executors.select_running_rotations_for_server(
            session=session,
            server_id=params.server_id,
        )

    return await run_read(_read)


async def handle_find_user_shift_overlap_conflict(
    *,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    start_utc: datetime,
    end_utc: datetime,
    exclude_rotation_id: UUIDInput | None = None,
    exclude_slot_ids: Iterable[UUIDInput] = (),
) -> UserShiftOverlapConflict | None:
    """Validates window bounds and finds the earliest overlapping running shift in `server_id`."""
    params = FindUserShiftOverlapInput(
        server_id=server_id,
        user_id=user_id,
        start_utc=start_utc,
        end_utc=end_utc,
        exclude_rotation_id=exclude_rotation_id,
        exclude_slot_ids=exclude_slot_ids,
    )

    async def _read(session: AsyncSession) -> UserShiftOverlapConflict | None:
        return await override_executors.select_user_shift_overlap_conflict(
            session=session,
            server_id=params.server_id,
            user_id=params.user_id,
            start_utc=params.start_utc,
            end_utc=params.end_utc,
            exclude_rotation_id=params.exclude_rotation_id,
            exclude_slot_ids=params.exclude_slot_ids,
        )

    return await run_read(_read)


async def handle_get_user_rotations(
    *,
    user_id: SnowflakeInput,
    curr_time: datetime,
    server_id: SnowflakeInput | None = None,
) -> list[UserRotationRef]:
    """Validates lookup args and returns rotations where `user_id` is a member or shift holder."""
    params = GetUserRotationsInput(
        user_id=user_id,
        curr_time=curr_time,
        server_id=server_id,
    )

    async def _read(session: AsyncSession) -> list[UserRotationRef]:
        return await hook_executors.select_user_rotations(
            session=session,
            user_id=params.user_id,
            curr_time=params.curr_time,
            server_id=params.server_id,
        )

    return await run_read(_read)


async def handle_get_guild_rotation_roster_members(
    *,
    server_id: SnowflakeInput,
) -> list[GuildRotationMemberEntry]:
    """Validates `server_id` and returns all permanent rotation roster members in that server."""
    params = GetGuildRotationRosterMembersInput(server_id=server_id)

    async def _read(session: AsyncSession) -> list[GuildRotationMemberEntry]:
        return await hook_executors.select_guild_rotation_roster_members(
            session=session,
            server_id=params.server_id,
        )

    return await run_read(_read)


async def handle_get_rotation_scheduled_holder_ids(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    curr_time: datetime,
) -> list[int] | None:
    """Validates IDs and returns distinct user IDs holding shifts ending after `curr_time`."""
    params = GetRotationScheduledHolderIdsInput(
        rotation_id=rotation_id,
        server_id=server_id,
        curr_time=curr_time,
    )

    async def _read(session: AsyncSession) -> list[int] | None:
        resolved_rotation_id = await common_executors.resolve_rotation_id(
            session=session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
        )
        if resolved_rotation_id is None:
            return None
        return await hook_executors.select_rotation_scheduled_holder_ids(
            session=session,
            rotation_id=resolved_rotation_id,
            curr_time=params.curr_time,
        )

    return await run_read(_read)


async def handle_get_next_rotation_wake_utc(
    *,
    curr_time: datetime,
) -> datetime | None:
    """Validates `curr_time` and returns the earliest scheduler wake timestamp across running rotations."""
    params = CurrTimeInput(curr_time=curr_time)

    async def _read(session: AsyncSession) -> datetime | None:
        return await scheduler_executors.select_next_rotation_wake_utc(
            session=session,
            curr_time=params.curr_time,
        )

    return await run_read(_read)


async def handle_get_due_checkin_shifts(
    *,
    curr_time: datetime,
) -> list[RotationSchedulerDueShift]:
    """Validates `curr_time` and returns pending shifts due for T-15m check-in pings."""
    params = CurrTimeInput(curr_time=curr_time)

    async def _read(session: AsyncSession) -> list[RotationSchedulerDueShift]:
        return await scheduler_executors.select_due_checkin_shifts(
            session=session,
            curr_time=params.curr_time,
        )

    return await run_read(_read)


async def handle_get_due_unconfirmed_checkin_shifts(
    *,
    curr_time: datetime,
) -> list[RotationSchedulerDueShift]:
    """Validates `curr_time` and returns pinged shifts whose grace-aware deadline has passed."""
    params = CurrTimeInput(curr_time=curr_time)

    async def _read(session: AsyncSession) -> list[RotationSchedulerDueShift]:
        return await scheduler_executors.select_due_unconfirmed_checkin_shifts(
            session=session,
            curr_time=params.curr_time,
        )

    return await run_read(_read)


async def handle_get_due_noshow_seeking_fill_shifts(
    *,
    curr_time: datetime,
) -> list[RotationSchedulerDueShift]:
    """Validates `curr_time` and returns unconfirmed `seeking_fill` shifts past T+15m."""
    params = CurrTimeInput(curr_time=curr_time)

    async def _read(session: AsyncSession) -> list[RotationSchedulerDueShift]:
        return await scheduler_executors.select_due_noshow_seeking_fill_shifts(
            session=session,
            curr_time=params.curr_time,
        )

    return await run_read(_read)


async def handle_get_due_fill_escalation_requests(
    *,
    curr_time: datetime,
) -> list[RotationSchedulerDueFillRequest]:
    """Validates `curr_time` and returns active fill requests due for their next escalation batch."""
    params = CurrTimeInput(curr_time=curr_time)

    async def _read(session: AsyncSession) -> list[RotationSchedulerDueFillRequest]:
        return await scheduler_executors.select_due_fill_escalation_requests(
            session=session,
            curr_time=params.curr_time,
        )

    return await run_read(_read)


async def handle_get_running_rotations_needing_horizon_replenishment(
    *,
    curr_time: datetime,
) -> list[RotationSchedulerHorizonCandidate]:
    """Validates `curr_time` and returns running rotations whose horizon is within 18 hours of `curr_time`."""
    params = CurrTimeInput(curr_time=curr_time)

    async def _read(session: AsyncSession) -> list[RotationSchedulerHorizonCandidate]:
        return await scheduler_executors.select_running_rotations_needing_horizon_replenishment(
            session=session,
            curr_time=params.curr_time,
        )

    return await run_read(_read)


async def handle_get_running_rotations_for_sticky_sync() -> list[RotationSchedulerHorizonCandidate]:
    """Returns all running rotations for startup sticky cache warmup and boundary sync."""

    async def _read(session: AsyncSession) -> list[RotationSchedulerHorizonCandidate]:
        return await scheduler_executors.select_running_rotations_for_sticky_sync(session=session)

    return await run_read(_read)


async def handle_get_rotation_sticky_snapshot(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    curr_time: datetime,
) -> RotationStickySnapshot | None:
    """Validates inputs and returns the full sticky claim board snapshot for a rotation."""
    params = GetRotationStickySnapshotInput(
        rotation_id=rotation_id,
        server_id=server_id,
        curr_time=curr_time,
    )

    async def _read(session: AsyncSession) -> RotationStickySnapshot | None:
        return await scheduler_executors.select_rotation_sticky_snapshot(
            session=session,
            rotation_id=params.rotation_id,
            server_id=params.server_id,
            curr_time=params.curr_time,
        )

    return await run_read(_read)


async def handle_get_active_rotation_roster_first_characters() -> list[ActiveRosterCharacterRef]:
    """Returns the oldest registered character for each user on any running rotation roster."""

    async def _read(session: AsyncSession) -> list[ActiveRosterCharacterRef]:
        return await scheduler_executors.select_active_rotation_roster_first_characters(session=session)

    return await run_read(_read)
