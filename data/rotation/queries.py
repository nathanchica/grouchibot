from collections.abc import Iterable
from datetime import datetime

from data.common.types import SnowflakeInput, UUIDInput
from data.rotation.constants import (
    DEFAULT_ROTATION_MEMBERS_PAGE_SIZE,
    DEFAULT_ROTATION_PAGE_SIZE,
    MAX_ROTATION_TEAMS,
    MAX_TEAM_SLOTS,
    RotationStatus,
)
from data.rotation.models import Rotation, RotationSlot, RotationTeam
from data.rotation.query_handlers import (
    handle_find_user_shift_overlap_conflict,
    handle_get_active_rotation_roster_first_characters,
    handle_get_due_checkin_shifts,
    handle_get_due_fill_escalation_requests,
    handle_get_due_noshow_seeking_fill_shifts,
    handle_get_due_unconfirmed_checkin_shifts,
    handle_get_guild_rotation_roster_members,
    handle_get_next_rotation_wake_utc,
    handle_get_rotation,
    handle_get_rotation_members,
    handle_get_rotation_scheduled_holder_ids,
    handle_get_rotation_scheduling_snapshot,
    handle_get_rotation_slot,
    handle_get_rotation_slots,
    handle_get_rotation_sticky_snapshot,
    handle_get_rotation_summary,
    handle_get_rotation_team_inspector,
    handle_get_rotation_team_slots,
    handle_get_rotation_teams,
    handle_get_rotations,
    handle_get_running_rotations_for_server,
    handle_get_running_rotations_for_sticky_sync,
    handle_get_running_rotations_needing_horizon_replenishment,
    handle_get_user_rotations,
    handle_search_rotation_slots_autocomplete,
    handle_search_rotation_teams_autocomplete,
)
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


async def get_rotation(
    *,
    server_id: SnowflakeInput | None = None,
    rotation_id: UUIDInput | None = None,
    alias: str | None = None,
    channel_id: SnowflakeInput | None = None,
) -> Rotation | None:
    """Fetches a single rotation by UUID, `(server_id, alias)`, or `(server_id, channel_id)`.

    Args:
        server_id: Server Discord snowflake ID (required when looking up by `alias` or
            `channel_id`, or an optional server guard when looking up by `rotation_id`).
        rotation_id: Rotation UUID primary key (provide one of `rotation_id`, `alias`, or `channel_id`).
        alias: Case-normalized rotation alias within `server_id`.
        channel_id: Bound Discord text channel or thread ID within `server_id`.

    Returns:
        The matching `Rotation` with its backing `party`, `leaders`, `members`, `teams`,
        `slots`, and `priorities` loaded, or `None` if not found.
    """
    return await handle_get_rotation(
        server_id=server_id,
        rotation_id=rotation_id,
        alias=alias,
        channel_id=channel_id,
    )


async def get_rotations(
    *,
    server_id: SnowflakeInput,
    page: int = 0,
    page_size: int = DEFAULT_ROTATION_PAGE_SIZE,
    alias_prefix: str = "",
    status: RotationStatus | str | None = None,
) -> RotationListPage:
    """Loads a paginated, filtered list of rotations for a server sorted by alias.

    Args:
        server_id: Server Discord snowflake ID.
        page: Zero-based page index (clamped to the valid page range).
        page_size: Maximum number of rotations per page (must be positive).
        alias_prefix: Optional case-insensitive prefix filter matched against `Party.alias`.
        status: Optional `RotationStatus` filter (`None` includes both running and stopped).

    Returns:
        A `RotationListPage` ordered by `alias` ascending.
    """
    return await handle_get_rotations(
        server_id=server_id,
        page=page,
        page_size=page_size,
        alias_prefix=alias_prefix,
        status=status,
    )


async def get_rotation_summary(
    *,
    server_id: SnowflakeInput,
    rotation_id: UUIDInput | None = None,
    alias: str | None = None,
    channel_id: SnowflakeInput | None = None,
    member_user_id: SnowflakeInput | None = None,
    as_of_utc: datetime | None = None,
) -> RotationSummary | None:
    """Loads compact metadata, leader IDs, roster count, and team summaries for a rotation.

    Args:
        server_id: Server Discord snowflake ID.
        rotation_id: Rotation UUID primary key (provide one of `rotation_id`, `alias`, or `channel_id`).
        alias: Rotation alias within `server_id`.
        channel_id: Bound Discord text channel or thread ID within `server_id`.
        member_user_id: Optional user ID to check for active roster membership (`is_member`).
        as_of_utc: Optional UTC timestamp used to compute active shift holders when running.

    Returns:
        A `RotationSummary` for the matching rotation, or `None` if no matching rotation exists.
    """
    return await handle_get_rotation_summary(
        server_id=server_id,
        rotation_id=rotation_id,
        alias=alias,
        channel_id=channel_id,
        member_user_id=member_user_id,
        as_of_utc=as_of_utc,
    )


async def get_rotation_members(
    *,
    server_id: SnowflakeInput,
    rotation_id: UUIDInput | None = None,
    alias: str | None = None,
    channel_id: SnowflakeInput | None = None,
    page: int = 0,
    page_size: int = DEFAULT_ROTATION_MEMBERS_PAGE_SIZE,
    leaders_first: bool = True,
) -> RotationMembersPage | None:
    """Loads one paginated slice of roster members belonging to a rotation.

    Args:
        server_id: Server Discord snowflake ID.
        rotation_id: Rotation UUID primary key (provide one of `rotation_id`, `alias`, or `channel_id`).
        alias: Rotation alias within `server_id`.
        channel_id: Bound Discord text channel or thread ID within `server_id`.
        page: Zero-based page index (clamped to the valid page range).
        page_size: Maximum number of members per page (must be positive).
        leaders_first: Whether to sort rotation leaders before non-leader roster members (ordered
            by `joined_at` ascending, then `user_id` ascending within each group).

    Returns:
        A `RotationMembersPage`, or `None` if the rotation does not exist.
    """
    return await handle_get_rotation_members(
        server_id=server_id,
        rotation_id=rotation_id,
        alias=alias,
        channel_id=channel_id,
        page=page,
        page_size=page_size,
        leaders_first=leaders_first,
    )


async def get_rotation_teams(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
) -> list[RotationTeam] | None:
    """Loads all ordered teams belonging to a rotation.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.

    Returns:
        Ordered list of `RotationTeam` rows, or `None` if the rotation does not exist.
    """
    return await handle_get_rotation_teams(
        rotation_id=rotation_id,
        server_id=server_id,
    )


async def get_rotation_team_slots(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    team_id: UUIDInput,
    as_of_utc: datetime | None = None,
) -> list[RotationSlotSummary] | None:
    """Loads ordered `RotationSlotSummary` rows for a single team.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        team_id: Target team UUID primary key.
        as_of_utc: Optional UTC timestamp used to compute active shift holders when running.

    Returns:
        Ordered list of `RotationSlotSummary` rows, or `None` if the rotation does not exist.
    """
    return await handle_get_rotation_team_slots(
        rotation_id=rotation_id,
        server_id=server_id,
        team_id=team_id,
        as_of_utc=as_of_utc,
    )


async def get_rotation_team_inspector(
    *,
    server_id: SnowflakeInput,
    team_id: UUIDInput,
    rotation_id: UUIDInput | None = None,
    alias: str | None = None,
    channel_id: SnowflakeInput | None = None,
    member_user_id: SnowflakeInput | None = None,
    as_of_utc: datetime | None = None,
) -> RotationTeamInspectorSnapshot | None:
    """Loads a rotation summary and verified single-team inspector slots in one read transaction.

    Args:
        server_id: Server Discord snowflake ID.
        team_id: Target team UUID primary key.
        rotation_id: Rotation UUID primary key (provide one of `rotation_id`, `alias`, or `channel_id`).
        alias: Rotation alias within `server_id`.
        channel_id: Bound Discord text channel or thread ID within `server_id`.
        member_user_id: Optional user ID to check for active roster membership (`is_member`).
        as_of_utc: Optional UTC timestamp used to compute active shift holders when running.

    Returns:
        A `RotationTeamInspectorSnapshot` (with `team=None` if the team is missing), or `None` if
        no matching rotation exists.
    """
    return await handle_get_rotation_team_inspector(
        server_id=server_id,
        team_id=team_id,
        rotation_id=rotation_id,
        alias=alias,
        channel_id=channel_id,
        member_user_id=member_user_id,
        as_of_utc=as_of_utc,
    )


async def get_rotation_slots(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
) -> list[RotationTeam] | None:
    """Loads all teams with eager-loaded slots and priorities for a rotation.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.

    Returns:
        Ordered list of `RotationTeam` rows with `slots` and `priorities` loaded, or `None` if missing.
    """
    return await handle_get_rotation_slots(
        rotation_id=rotation_id,
        server_id=server_id,
    )


async def get_rotation_slot(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
) -> RotationSlot | None:
    """Loads a single `RotationSlot` with its `team` and `priorities`.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        slot_id: Target slot UUID primary key.

    Returns:
        The matching `RotationSlot` with `team` and `priorities` loaded, or `None` if missing.
    """
    return await handle_get_rotation_slot(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
    )


async def search_rotation_teams_autocomplete(
    *,
    server_id: SnowflakeInput,
    channel_id: SnowflakeInput,
    query: str = "",
    limit: int = MAX_ROTATION_TEAMS,
    leader_user_id: SnowflakeInput | None = None,
) -> list[RotationTeamAutocompleteEntry]:
    """Searches teams in the rotation bound to `(server_id, channel_id)` for slash autocomplete.

    Args:
        server_id: Server Discord snowflake ID.
        channel_id: Bound Discord text channel or thread ID.
        query: Optional case-insensitive substring filter matched against team names.
        limit: Maximum number of entries to return.
        leader_user_id: Optional Discord user ID required to exist in `party_leaders` for the rotation.

    Returns:
        List of `RotationTeamAutocompleteEntry` records ordered by `sort_order` ascending.
    """
    return await handle_search_rotation_teams_autocomplete(
        server_id=server_id,
        channel_id=channel_id,
        query=query,
        limit=limit,
        leader_user_id=leader_user_id,
    )


async def search_rotation_slots_autocomplete(
    *,
    server_id: SnowflakeInput,
    channel_id: SnowflakeInput,
    query: str = "",
    limit: int = MAX_TEAM_SLOTS,
    leader_user_id: SnowflakeInput | None = None,
) -> tuple[int, list[RotationSlotAutocompleteEntry]]:
    """Searches slots in the rotation bound to `(server_id, channel_id)` for slash autocomplete.

    Args:
        server_id: Server Discord snowflake ID.
        channel_id: Bound Discord text channel or thread ID.
        query: Optional case-insensitive substring filter matched against team and slot names.
        limit: Maximum number of entries to return.
        leader_user_id: Optional Discord user ID required to exist in `party_leaders` for the rotation.

    Returns:
        Tuple of `(total_team_count, entries)` ordered by team and slot `sort_order` ascending.
    """
    return await handle_search_rotation_slots_autocomplete(
        server_id=server_id,
        channel_id=channel_id,
        query=query,
        limit=limit,
        leader_user_id=leader_user_id,
    )


async def get_rotation_scheduling_snapshot(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    window_start_utc: datetime,
    window_end_utc: datetime,
    history_start_utc: datetime,
    probe_end_utc: datetime,
) -> RotationSchedulingSnapshot | None:
    """Batch-loads a rotation and its scheduling context in one read transaction.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        window_start_utc: Inclusive start of the active scheduling window in UTC.
        window_end_utc: Exclusive end of the active scheduling horizon in UTC.
        history_start_utc: Inclusive start of the historical fairness window in UTC.
        probe_end_utc: Exclusive end of the `+30m` horizon lookahead probe in UTC.

    Returns:
        A `RotationSchedulingSnapshot`, or `None` if no matching rotation exists.
    """
    return await handle_get_rotation_scheduling_snapshot(
        rotation_id=rotation_id,
        server_id=server_id,
        window_start_utc=window_start_utc,
        window_end_utc=window_end_utc,
        history_start_utc=history_start_utc,
        probe_end_utc=probe_end_utc,
    )


async def get_running_rotations_for_server(
    *,
    server_id: SnowflakeInput,
) -> list[RunningRotationRef]:
    """Lists all running rotations in `server_id` ordered deterministically by start time.

    Args:
        server_id: Server Discord snowflake ID.

    Returns:
        List of `RunningRotationRef` entries ordered by `started_at` ascending then `id`.
    """
    return await handle_get_running_rotations_for_server(server_id=server_id)


async def find_user_shift_overlap_conflict(
    *,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    start_utc: datetime,
    end_utc: datetime,
    exclude_rotation_id: UUIDInput | None = None,
    exclude_slot_ids: Iterable[UUIDInput] = (),
) -> UserShiftOverlapConflict | None:
    """Finds the earliest running shift in `server_id` overlapping `[start_utc, end_utc)` for `user_id`.

    Args:
        server_id: Server Discord snowflake ID.
        user_id: Target user Discord snowflake ID.
        start_utc: Inclusive start of the candidate interval in UTC.
        end_utc: Exclusive end of the candidate interval in UTC.
        exclude_rotation_id: Optional rotation UUID scoping `exclude_slot_ids`.
        exclude_slot_ids: Optional iterable of slot UUIDs to exclude from conflict detection.

    Returns:
        A `UserShiftOverlapConflict` for the earliest conflicting running shift, or `None`.
    """
    return await handle_find_user_shift_overlap_conflict(
        server_id=server_id,
        user_id=user_id,
        start_utc=start_utc,
        end_utc=end_utc,
        exclude_rotation_id=exclude_rotation_id,
        exclude_slot_ids=exclude_slot_ids,
    )


async def get_user_rotations(
    *,
    user_id: SnowflakeInput,
    curr_time: datetime,
    server_id: SnowflakeInput | None = None,
) -> list[UserRotationRef]:
    """Lists rotations where `user_id` is a permanent roster member or holds an active/future shift.

    Args:
        user_id: Target user Discord snowflake ID.
        curr_time: Current UTC cutoff used to include shifts with `end_utc > curr_time`.
        server_id: Optional Discord server snowflake ID to restrict the scan to one guild.

    Returns:
        List of `UserRotationRef` entries ordered by `server_id` ascending, `started_at` ascending
        (nulls last), and `rotation_id` ascending.
    """
    return await handle_get_user_rotations(
        user_id=user_id,
        curr_time=curr_time,
        server_id=server_id,
    )


async def get_guild_rotation_roster_members(
    *,
    server_id: SnowflakeInput,
) -> list[GuildRotationMemberEntry]:
    """Lists all permanent rotation roster members across every rotation in `server_id`.

    Args:
        server_id: Server Discord snowflake ID.

    Returns:
        List of `GuildRotationMemberEntry` rows ordered by `started_at` ascending (nulls last),
        `rotation_id` ascending, and `user_id` ascending.
    """
    return await handle_get_guild_rotation_roster_members(server_id=server_id)


async def get_rotation_scheduled_holder_ids(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    curr_time: datetime,
) -> list[int] | None:
    """Lists distinct user IDs holding an active or upcoming shift in `rotation_id`.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        curr_time: Current UTC cutoff used to include shifts with `end_utc > curr_time`.

    Returns:
        Sorted list of distinct Discord user IDs holding shifts ending after `curr_time`, or
        `None` if the rotation does not exist in `server_id`.
    """
    return await handle_get_rotation_scheduled_holder_ids(
        rotation_id=rotation_id,
        server_id=server_id,
        curr_time=curr_time,
    )


async def get_next_rotation_wake_utc(
    *,
    curr_time: datetime,
) -> datetime | None:
    """Computes the earliest future scheduler wake timestamp across all running rotations.

    Args:
        curr_time: Current UTC timestamp used as the baseline for wake calculations.

    Returns:
        Earliest UTC wake timestamp across all 6 scheduler wake categories, or `None`
        when no running rotations have pending wakes.
    """
    return await handle_get_next_rotation_wake_utc(curr_time=curr_time)


async def get_due_checkin_shifts(
    *,
    curr_time: datetime,
) -> list[RotationSchedulerDueShift]:
    """Lists pending shifts within 15 minutes of start on running rotations.

    Args:
        curr_time: Current UTC timestamp.

    Returns:
        List of `RotationSchedulerDueShift` entries ordered by `start_utc` and `shift_id`.
    """
    return await handle_get_due_checkin_shifts(curr_time=curr_time)


async def get_due_unconfirmed_checkin_shifts(
    *,
    curr_time: datetime,
) -> list[RotationSchedulerDueShift]:
    """Lists pinged shifts whose grace-aware confirmation deadline has arrived.

    Args:
        curr_time: Current UTC timestamp.

    Returns:
        List of `RotationSchedulerDueShift` entries ordered by `start_utc` and `shift_id`.
    """
    return await handle_get_due_unconfirmed_checkin_shifts(curr_time=curr_time)


async def get_due_noshow_seeking_fill_shifts(
    *,
    curr_time: datetime,
) -> list[RotationSchedulerDueShift]:
    """Lists `seeking_fill` shifts past T+15m backed by an active `checkin_unconfirmed` fill.

    Args:
        curr_time: Current UTC timestamp.

    Returns:
        List of `RotationSchedulerDueShift` entries with `fill_request_id` and `fill_reason`
        populated, ordered by `start_utc` and `shift_id`.
    """
    return await handle_get_due_noshow_seeking_fill_shifts(curr_time=curr_time)


async def get_due_fill_escalation_requests(
    *,
    curr_time: datetime,
) -> list[RotationSchedulerDueFillRequest]:
    """Lists active fill requests on running rotations due for their next escalation batch.

    Args:
        curr_time: Current UTC timestamp.

    Returns:
        List of `RotationSchedulerDueFillRequest` entries ordered by `next_escalation_at`
        and `fill_request_id`.
    """
    return await handle_get_due_fill_escalation_requests(curr_time=curr_time)


async def get_running_rotations_needing_horizon_replenishment(
    *,
    curr_time: datetime,
) -> list[RotationSchedulerHorizonCandidate]:
    """Lists running rotations whose materialized horizon is within 18 hours of `curr_time`.

    Args:
        curr_time: Current UTC timestamp.

    Returns:
        List of `RotationSchedulerHorizonCandidate` entries ordered by `horizon_end_utc`
        and `rotation_id`.
    """
    return await handle_get_running_rotations_needing_horizon_replenishment(curr_time=curr_time)


async def get_running_rotations_for_sticky_sync() -> list[RotationSchedulerHorizonCandidate]:
    """Lists all running rotations for startup sticky cache warmup and boundary sync.

    Returns:
        List of `RotationSchedulerHorizonCandidate` entries ordered by `server_id` and `rotation_id`.
    """
    return await handle_get_running_rotations_for_sticky_sync()


async def get_rotation_sticky_snapshot(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    curr_time: datetime,
) -> RotationStickySnapshot | None:
    """Loads teams, slots, active/future shifts, and active fills for sticky board rendering.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        curr_time: Current UTC cutoff used to exclude ended shifts and expired fill requests.

    Returns:
        A `RotationStickySnapshot`, or `None` if the rotation does not exist in `server_id`.
    """
    return await handle_get_rotation_sticky_snapshot(
        rotation_id=rotation_id,
        server_id=server_id,
        curr_time=curr_time,
    )


async def get_active_rotation_roster_first_characters() -> list[ActiveRosterCharacterRef]:
    """Lists the oldest registered character for each user on any running rotation roster.

    Returns:
        List of `ActiveRosterCharacterRef` entries ordered by `user_id` ascending.
    """
    return await handle_get_active_rotation_roster_first_characters()
