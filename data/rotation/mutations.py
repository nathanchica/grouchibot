from collections.abc import Iterable
from datetime import datetime

from data.common.types import SnowflakeInput, UUIDInput
from data.party.constants import PartyAccess
from data.rotation.models import Rotation
from data.rotation.mutation_handlers.hooks import handle_vacate_rotation_shifts_for_users
from data.rotation.mutation_handlers.overrides import (
    handle_apply_rotation_slot_assign,
    handle_apply_rotation_slot_swap,
    handle_apply_rotation_slot_unassign,
    handle_clear_rotation_slot_seed,
    handle_set_rotation_slot_seed,
)
from data.rotation.mutation_handlers.roster import (
    handle_create_rotation_leaders,
    handle_create_rotation_members,
    handle_delete_rotation_leaders,
    handle_remove_rotation_member,
)
from data.rotation.mutation_handlers.rotations import (
    handle_create_rotation,
    handle_delete_rotation,
    handle_update_rotation,
)
from data.rotation.mutation_handlers.scheduler import (
    handle_prune_rotation_history,
    handle_run_rotation_startup_catch_up,
    handle_update_rotation_sticky_message_id,
)
from data.rotation.mutation_handlers.scheduling import (
    handle_start_rotation_schedule,
    handle_stop_rotation_schedule,
    handle_sync_rotation_shifts,
)
from data.rotation.mutation_handlers.teams_slots import (
    handle_create_rotation_slot,
    handle_create_rotation_team,
    handle_delete_rotation_slot,
    handle_delete_rotation_team,
    handle_rename_rotation_slot,
    handle_rename_rotation_team,
    handle_set_rotation_slot_priorities,
)
from data.rotation.types import (
    ApplyRotationSlotAssignResult,
    ApplyRotationSlotSwapResult,
    ApplyRotationSlotUnassignResult,
    ClearRotationSlotSeedResult,
    CreateRotationLeadersResult,
    CreateRotationMembersResult,
    CreateRotationSlotResult,
    CreateRotationTeamResult,
    DeleteRotationLeadersResult,
    DeleteRotationSlotResult,
    DeleteRotationTeamResult,
    RemoveRotationMemberResult,
    RenameRotationSlotResult,
    RenameRotationTeamResult,
    RotationHistoricalPruneResult,
    RotationShiftEndUpdate,
    RotationShiftWrite,
    RotationStartupCatchUpResult,
    SetRotationSlotPrioritiesResult,
    SetRotationSlotSeedResult,
    StartRotationResult,
    StopRotationResult,
    SyncRotationShiftsResult,
    VacateRotationShiftsForUsersResult,
)
from utils.types import UNSET, UnsetType


async def create_rotation(
    *,
    server_id: SnowflakeInput,
    name: str,
    alias: str,
    creator_id: SnowflakeInput,
    channel_id: SnowflakeInput,
    curr_time: datetime,
    access: PartyAccess | str = PartyAccess.PUBLIC,
    description: str | None = None,
    role_id: SnowflakeInput | None = None,
) -> Rotation:
    """Creates a new channel-bound rotation with the creator as initial leader and default `Team 1`.

    Args:
        server_id: Server Discord snowflake ID.
        name: Single-line rotation display name (1-50 characters).
        alias: Unique lowercase rotation alias within `server_id` (1-8 chars, non-reserved).
        creator_id: Discord snowflake ID of the Server Admin creating the rotation.
        channel_id: Discord text channel or thread ID bound 1:1 to this rotation.
        curr_time: Current UTC timestamp written to creation and leadership timestamps.
        access: Rotation join access mode (`PUBLIC` or `PRIVATE`).
        description: Optional single-line rotation description (up to 50 characters).
        role_id: Optional non-mentionable Discord role ID managed for this rotation.

    Returns:
        The persisted `Rotation` with its backing `party`, `leaders`, `members`, and `Team 1` loaded.
    """
    return await handle_create_rotation(
        server_id=server_id,
        name=name,
        alias=alias,
        creator_id=creator_id,
        channel_id=channel_id,
        curr_time=curr_time,
        access=access,
        description=description,
        role_id=role_id,
    )


async def update_rotation(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    curr_time: datetime,
    name: str | UnsetType = UNSET,
    alias: str | UnsetType = UNSET,
    access: PartyAccess | str | UnsetType = UNSET,
    description: str | UnsetType | None = UNSET,
    role_id: SnowflakeInput | UnsetType | None = UNSET,
    channel_id: SnowflakeInput | UnsetType = UNSET,
) -> Rotation | None:
    """Partially updates editable metadata or the bound channel on an existing rotation.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        curr_time: Current UTC timestamp written to `updated_at`.
        name: Updated display name, or `UNSET` to leave unchanged.
        alias: Updated unique server alias, or `UNSET` to leave unchanged.
        access: Updated join access mode, or `UNSET` to leave unchanged.
        description: Updated description, `None` to clear, or `UNSET` to leave unchanged.
        role_id: Updated Discord role ID, `None` to clear, or `UNSET` to leave unchanged.
        channel_id: Updated Discord text channel or thread ID, or `UNSET` to leave unchanged.

    Returns:
        The updated `Rotation` with relationships loaded, or `None` if missing.
    """
    return await handle_update_rotation(
        rotation_id=rotation_id,
        server_id=server_id,
        curr_time=curr_time,
        name=name,
        alias=alias,
        access=access,
        description=description,
        role_id=role_id,
        channel_id=channel_id,
    )


async def delete_rotation(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
) -> Rotation | None:
    """Deletes a rotation and cascades to its backing party, teams, slots, shifts, and fills.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.

    Returns:
        The deleted `Rotation` snapshot with relationships loaded, or `None` if missing.
    """
    return await handle_delete_rotation(
        rotation_id=rotation_id,
        server_id=server_id,
    )


async def create_rotation_members(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    user_ids: Iterable[SnowflakeInput],
    curr_time: datetime,
) -> CreateRotationMembersResult | None:
    """Adds one or more permanent members to a rotation roster while enforcing capacity limits.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        user_ids: Non-empty iterable of Discord user IDs to add (deduplicated).
        curr_time: Current UTC timestamp written to `joined_at` and `updated_at`.

    Returns:
        A `CreateRotationMembersResult` containing the updated `Rotation`, `created_user_ids`,
        and `skipped_user_ids`, or `None` if the rotation does not exist.
    """
    return await handle_create_rotation_members(
        rotation_id=rotation_id,
        server_id=server_id,
        user_ids=user_ids,
        curr_time=curr_time,
    )


async def remove_rotation_member(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    curr_time: datetime,
) -> RemoveRotationMemberResult | None:
    """Atomically removes a user from a rotation roster, slot priorities, pre-start seeds, and shifts.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        user_id: Target user's Discord snowflake ID.
        curr_time: Current UTC cutoff timestamp for truncating active shifts, deleting upcoming shifts,
            and updating `updated_at`.

    Returns:
        A `RemoveRotationMemberResult` summarizing all cleaned-up state, or `None` if the rotation
        does not exist.
    """
    return await handle_remove_rotation_member(
        rotation_id=rotation_id,
        server_id=server_id,
        user_id=user_id,
        curr_time=curr_time,
    )


async def create_rotation_leaders(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    user_ids: Iterable[SnowflakeInput],
    curr_time: datetime,
) -> CreateRotationLeadersResult | None:
    """Adds one or more leader rows to a rotation without requiring roster membership.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        user_ids: Non-empty iterable of user IDs to promote (deduplicated).
        curr_time: Current UTC timestamp written to `promoted_at` and `updated_at`.

    Returns:
        A `CreateRotationLeadersResult` with the updated `Rotation`, `created_user_ids`, and
        `skipped_user_ids`, or `None` if the rotation does not exist.
    """
    return await handle_create_rotation_leaders(
        rotation_id=rotation_id,
        server_id=server_id,
        user_ids=user_ids,
        curr_time=curr_time,
    )


async def delete_rotation_leaders(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    user_ids: Iterable[SnowflakeInput],
    curr_time: datetime,
) -> DeleteRotationLeadersResult | None:
    """Removes one or more leader rows from a rotation (leaderless rotations are permitted).

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        user_ids: Non-empty iterable of user IDs to demote (deduplicated).
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        A `DeleteRotationLeadersResult` with the updated `Rotation`, `deleted_user_ids`, and
        `skipped_user_ids`, or `None` if the rotation does not exist.
    """
    return await handle_delete_rotation_leaders(
        rotation_id=rotation_id,
        server_id=server_id,
        user_ids=user_ids,
        curr_time=curr_time,
    )


async def create_rotation_team(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    name: str,
    curr_time: datetime,
) -> CreateRotationTeamResult | None:
    """Adds a new named team to a rotation while enforcing `MAX_ROTATION_TEAMS`.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        name: Single-line team display name (1-50 characters).
        curr_time: Current UTC timestamp written to creation and `updated_at`.

    Returns:
        A `CreateRotationTeamResult`, or `None` if the rotation does not exist.
    """
    return await handle_create_rotation_team(
        rotation_id=rotation_id,
        server_id=server_id,
        name=name,
        curr_time=curr_time,
    )


async def rename_rotation_team(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    team_id: UUIDInput,
    name: str,
    curr_time: datetime,
) -> RenameRotationTeamResult | None:
    """Renames an existing rotation team (including case-only renames).

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        team_id: Target team UUID primary key.
        name: New single-line team display name (1-50 characters).
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        A `RenameRotationTeamResult`, or `None` if the rotation or team does not exist.
    """
    return await handle_rename_rotation_team(
        rotation_id=rotation_id,
        server_id=server_id,
        team_id=team_id,
        name=name,
        curr_time=curr_time,
    )


async def delete_rotation_team(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    team_id: UUIDInput,
    curr_time: datetime,
) -> DeleteRotationTeamResult | None:
    """Deletes a rotation team while guarding against deleting the last slotted team when running.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        team_id: Target team UUID primary key.
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        A `DeleteRotationTeamResult`, or `None` if the rotation or team does not exist.
    """
    return await handle_delete_rotation_team(
        rotation_id=rotation_id,
        server_id=server_id,
        team_id=team_id,
        curr_time=curr_time,
    )


async def create_rotation_slot(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    team_id: UUIDInput,
    name: str,
    curr_time: datetime,
) -> CreateRotationSlotResult | None:
    """Adds a new named map slot to a team while enforcing `MAX_TEAM_SLOTS`.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        team_id: Owning team UUID primary key.
        name: Single-line slot display name (1-30 characters).
        curr_time: Current UTC timestamp written to creation and `updated_at`.

    Returns:
        A `CreateRotationSlotResult`, or `None` if the rotation or team does not exist.
    """
    return await handle_create_rotation_slot(
        rotation_id=rotation_id,
        server_id=server_id,
        team_id=team_id,
        name=name,
        curr_time=curr_time,
    )


async def rename_rotation_slot(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    name: str,
    curr_time: datetime,
) -> RenameRotationSlotResult | None:
    """Renames an existing rotation slot (including case-only renames).

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        slot_id: Target slot UUID primary key.
        name: New single-line slot display name (1-30 characters).
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        A `RenameRotationSlotResult`, or `None` if the rotation or slot does not exist.
    """
    return await handle_rename_rotation_slot(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        name=name,
        curr_time=curr_time,
    )


async def delete_rotation_slot(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    curr_time: datetime,
) -> DeleteRotationSlotResult | None:
    """Deletes a rotation slot while guarding against deleting the last slot when running.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        slot_id: Target slot UUID primary key.
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        A `DeleteRotationSlotResult`, or `None` if the rotation or slot does not exist.
    """
    return await handle_delete_rotation_slot(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        curr_time=curr_time,
    )


async def set_rotation_slot_priorities(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    user_ids: Iterable[SnowflakeInput],
    curr_time: datetime,
) -> SetRotationSlotPrioritiesResult | None:
    """Atomically replaces a slot's priority pool after verifying permanent roster membership.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        slot_id: Target slot UUID primary key.
        user_ids: Iterable of permanent roster member user IDs (empty clears the pool).
        curr_time: Current UTC timestamp written to new priority rows and `updated_at`.

    Returns:
        A `SetRotationSlotPrioritiesResult`, or `None` if the rotation or slot does not exist.
    """
    return await handle_set_rotation_slot_priorities(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        user_ids=user_ids,
        curr_time=curr_time,
    )


async def sync_rotation_shifts(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    curr_time: datetime,
    horizon_end_utc: datetime | None = None,
    delete_shift_ids: Iterable[UUIDInput] = (),
    end_updates: Iterable[RotationShiftEndUpdate] = (),
    new_shifts: Iterable[RotationShiftWrite] = (),
) -> SyncRotationShiftsResult | None:
    """Applies a GiST-safe shift diff and optional horizon update to a running rotation.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        curr_time: Current UTC timestamp written to shift and rotation `updated_at` columns.
        horizon_end_utc: Optional new exclusive schedule horizon end in UTC.
        delete_shift_ids: Unlocked shift UUIDs in `rotation_id` to delete.
        end_updates: In-place `end_utc` trims or extensions for existing shifts in `rotation_id`.
        new_shifts: New shift descriptors to insert into `rotation_shifts`.

    Returns:
        A `SyncRotationShiftsResult`, or `None` if the rotation does not exist.
    """
    return await handle_sync_rotation_shifts(
        rotation_id=rotation_id,
        server_id=server_id,
        curr_time=curr_time,
        horizon_end_utc=horizon_end_utc,
        delete_shift_ids=delete_shift_ids,
        end_updates=end_updates,
        new_shifts=new_shifts,
    )


async def start_rotation_schedule(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    started_at: datetime,
    horizon_end_utc: datetime,
    new_shifts: Iterable[RotationShiftWrite] = (),
) -> StartRotationResult | None:
    """Starts a stopped rotation atomically, clears pre-start seeds, and inserts initial shifts.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        started_at: Current UTC timestamp when the rotation starts.
        horizon_end_utc: Initial exclusive schedule horizon end in UTC.
        new_shifts: Initial shift descriptors materialized for the start horizon.

    Returns:
        A `StartRotationResult`, or `None` if the rotation does not exist.
    """
    return await handle_start_rotation_schedule(
        rotation_id=rotation_id,
        server_id=server_id,
        started_at=started_at,
        horizon_end_utc=horizon_end_utc,
        new_shifts=new_shifts,
    )


async def stop_rotation_schedule(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    curr_time: datetime,
    allow_already_stopped: bool = False,
) -> StopRotationResult | None:
    """Stops a running rotation atomically, truncating active shifts and cleaning up state.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        curr_time: Current UTC stop timestamp.
        allow_already_stopped: If `True`, returns a `was_running=False` no-op when already stopped.

    Returns:
        A `StopRotationResult`, or `None` if the rotation does not exist.
    """
    return await handle_stop_rotation_schedule(
        rotation_id=rotation_id,
        server_id=server_id,
        curr_time=curr_time,
        allow_already_stopped=allow_already_stopped,
    )


async def set_rotation_slot_seed(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    user_id: SnowflakeInput,
    duration_seconds: int | None = None,
    curr_time: datetime,
) -> SetRotationSlotSeedResult | None:
    """Pre-seeds a stopped rotation slot with an initial player and optional duration.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        slot_id: Target slot UUID primary key.
        user_id: Permanent roster member Discord snowflake ID to seed.
        duration_seconds: Optional 30-minute-stepped duration between 1,800 and 64,800 seconds.
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        A `SetRotationSlotSeedResult`, or `None` if the rotation or slot does not exist.
    """
    return await handle_set_rotation_slot_seed(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        user_id=user_id,
        duration_seconds=duration_seconds,
        curr_time=curr_time,
    )


async def clear_rotation_slot_seed(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    curr_time: datetime,
) -> ClearRotationSlotSeedResult | None:
    """Clears a pre-start seed assignment from a stopped rotation slot.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        slot_id: Target slot UUID primary key.
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        A `ClearRotationSlotSeedResult`, or `None` if the rotation or slot does not exist.
    """
    return await handle_clear_rotation_slot_seed(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        curr_time=curr_time,
    )


async def apply_rotation_slot_assign(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    user_id: SnowflakeInput,
    start_utc: datetime,
    end_utc: datetime,
    curr_time: datetime,
) -> ApplyRotationSlotAssignResult | None:
    """Applies a manual slot assignment over `[start_utc, end_utc)` on a running rotation.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        slot_id: Target slot UUID primary key.
        user_id: Assigned player Discord snowflake ID.
        start_utc: Inclusive start of the manual shift in UTC.
        end_utc: Exclusive end of the manual shift in UTC.
        curr_time: Current UTC timestamp for check-in status and `updated_at`.

    Returns:
        An `ApplyRotationSlotAssignResult`, or `None` if the rotation or slot does not exist.
    """
    return await handle_apply_rotation_slot_assign(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        user_id=user_id,
        start_utc=start_utc,
        end_utc=end_utc,
        curr_time=curr_time,
    )


async def apply_rotation_slot_unassign(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    target_utc: datetime,
    is_now: bool,
    curr_time: datetime,
) -> ApplyRotationSlotUnassignResult | None:
    """Vacates a contiguous shift chain on a running rotation slot and inserts a `slot_unassigned` opt-out.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        slot_id: Target slot UUID primary key.
        target_utc: Target UTC timestamp used when `is_now` is `False`.
        is_now: When `True`, vacates immediately starting from `curr_time`.
        curr_time: Current UTC timestamp.

    Returns:
        An `ApplyRotationSlotUnassignResult`, or `None` if the rotation or slot does not exist.
    """
    return await handle_apply_rotation_slot_unassign(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        target_utc=target_utc,
        is_now=is_now,
        curr_time=curr_time,
    )


async def apply_rotation_slot_swap(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_a_id: UUIDInput,
    slot_b_id: UUIDInput,
    curr_time: datetime,
) -> ApplyRotationSlotSwapResult | None:
    """Immediately swaps active contiguous shift chains between two slots in a running rotation.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        slot_a_id: First slot UUID primary key.
        slot_b_id: Second distinct slot UUID primary key.
        curr_time: Current UTC swap timestamp.

    Returns:
        An `ApplyRotationSlotSwapResult`, or `None` if the rotation or either slot does not exist.
    """
    return await handle_apply_rotation_slot_swap(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_a_id=slot_a_id,
        slot_b_id=slot_b_id,
        curr_time=curr_time,
    )


async def vacate_rotation_shifts_for_users(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    user_ids: Iterable[SnowflakeInput],
    curr_time: datetime,
) -> VacateRotationShiftsForUsersResult | None:
    """Atomically truncates active shifts and deletes upcoming shifts for one or more users.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        user_ids: Non-empty iterable of target user Discord snowflake IDs (deduplicated).
        curr_time: Current UTC cutoff timestamp for truncating active shifts and deleting future ones.

    Returns:
        A `VacateRotationShiftsForUsersResult` summarizing vacated shifts, or `None` if the rotation
        does not exist in `server_id`.
    """
    return await handle_vacate_rotation_shifts_for_users(
        rotation_id=rotation_id,
        server_id=server_id,
        user_ids=user_ids,
        curr_time=curr_time,
    )


async def run_rotation_startup_catch_up(
    *,
    curr_time: datetime,
) -> RotationStartupCatchUpResult:
    """Expires past-due active fill requests and flips missed pending check-ins to `not_required`.

    Args:
        curr_time: Current UTC startup timestamp.

    Returns:
        A `RotationStartupCatchUpResult` containing expired fill prompt references and the
        count of skipped pending check-in shifts.
    """
    return await handle_run_rotation_startup_catch_up(curr_time=curr_time)


async def prune_rotation_history(
    *,
    curr_time: datetime,
) -> RotationHistoricalPruneResult:
    """Prunes expired shifts (> 7 days), terminal fill requests (> 24 hours), and ended opt-outs.

    Args:
        curr_time: Current UTC maintenance timestamp.

    Returns:
        A `RotationHistoricalPruneResult` summarizing deleted row counts.
    """
    return await handle_prune_rotation_history(curr_time=curr_time)


async def update_rotation_sticky_message_id(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    sticky_message_id: SnowflakeInput | None,
    curr_time: datetime,
) -> bool:
    """Persists or clears `Rotation.sticky_message_id` for a server's rotation.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        sticky_message_id: Discord message ID of the live sticky claim board, or `None` to clear.
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        `True` if the rotation row existed in `server_id` and was updated, otherwise `False`.
    """
    return await handle_update_rotation_sticky_message_id(
        rotation_id=rotation_id,
        server_id=server_id,
        sticky_message_id=sticky_message_id,
        curr_time=curr_time,
    )
