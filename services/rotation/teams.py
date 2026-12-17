"""Team management services for rotations (add, rename, delete, and autocomplete)."""

import discord

from data.common.errors import (
    DuplicateRecordError,
    RotationLastSlotGuardError,
    RotationTeamCapacityError,
)
from data.common.types import UUIDInput
from data.rotation.cache import get_cached_channel_binding
from data.rotation.constants import MAX_ROTATION_TEAMS, RotationStatus
from data.rotation.mutations.teams_slots import create_rotation_team
from data.rotation.mutations.teams_slots import delete_rotation_team as delete_rotation_team_record
from data.rotation.mutations.teams_slots import rename_rotation_team as rename_rotation_team_record
from data.rotation.queries import search_rotation_teams_autocomplete
from services.common import resolve_now
from services.context import GuildContext
from services.rotation.errors import RotationError
from services.rotation.rotations import (
    ensure_rotation_leader_or_admin,
    load_rotation,
    raise_rotation_not_found,
    resolve_channel_autocomplete_leader_id,
    to_rotation_ctx,
    validate_channel_autocomplete_args,
)
from services.rotation.scheduling import recompute_rotation_if_running_locked
from services.rotation.types import (
    CreateRotationTeamOutcome,
    DeleteRotationTeamOutcome,
    RenameRotationTeamOutcome,
    RotationChannelAutocompleteScope,
    RotationRef,
    TeamAutocompleteCandidate,
    TeamDeleteContext,
    TeamRef,
)
from services.rotation.validation import (
    resolve_rotation_team,
    validate_rotation_team_name,
)


async def add_rotation_team(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
    name: str,
) -> CreateRotationTeamOutcome:
    """Adds a new named team to a rotation after leader/admin authorization and name validation."""
    validated_name = validate_rotation_team_name(name=name)
    rotation_ctx = to_rotation_ctx(ctx=ctx)

    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="team_add")
        await ensure_rotation_leader_or_admin(ctx=rotation_ctx, rotation=loaded, actor=actor, action="team_add")

        try:
            res = await create_rotation_team(
                rotation_id=loaded.id,
                server_id=rotation_ctx.guild_id,
                name=validated_name,
                curr_time=resolve_now(curr_time=rotation_ctx.curr_time),
            )
        except DuplicateRecordError as err:
            raise RotationError.team_already_exists(
                team_name=validated_name,
                alias=loaded.party.alias,
            ) from err
        except RotationTeamCapacityError as err:
            raise RotationError.team_capacity_reached(
                alias=loaded.party.alias,
                max_teams=err.max_teams,
                current_count=err.current_count,
            ) from err

        if res is None:
            raise_rotation_not_found(rotation=rotation, action="team_add")

    return CreateRotationTeamOutcome(
        rotation=res.rotation,
        team=res.team,
    )


async def rename_rotation_team(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
    team: TeamRef | str,
    new_name: str,
) -> RenameRotationTeamOutcome:
    """Renames an existing rotation team (including case-only renames) after leader/admin authorization."""
    validated_name = validate_rotation_team_name(name=new_name)
    rotation_ctx = to_rotation_ctx(ctx=ctx)

    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="team_rename")
        await ensure_rotation_leader_or_admin(ctx=rotation_ctx, rotation=loaded, actor=actor, action="team_rename")
        resolved_team = resolve_rotation_team(
            teams=loaded.teams,
            raw_team=team,
        )

        # Return immediately without writing when the team already has the exact target name.
        if resolved_team.name == validated_name:
            return RenameRotationTeamOutcome(
                rotation=loaded,
                team=resolved_team,
                previous_name=resolved_team.name,
                changed=False,
            )

        try:
            res = await rename_rotation_team_record(
                rotation_id=loaded.id,
                server_id=rotation_ctx.guild_id,
                team_id=resolved_team.id,
                name=validated_name,
                curr_time=resolve_now(curr_time=rotation_ctx.curr_time),
            )
        except DuplicateRecordError as err:
            raise RotationError.team_already_exists(
                team_name=validated_name,
                alias=loaded.party.alias,
            ) from err

        if res is None:
            raise RotationError.team_not_found(
                team_name=resolved_team.name,
                alias=loaded.party.alias,
            )

    return RenameRotationTeamOutcome(
        rotation=res.rotation,
        team=res.team,
        previous_name=res.previous_name,
        changed=(res.team.name != res.previous_name),
    )


async def prepare_team_delete(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
    team: TeamRef | str,
) -> TeamDeleteContext:
    """Resolves a team and pre-checks the running last-slotted-team guard before delete confirmation."""
    rotation_ctx = to_rotation_ctx(ctx=ctx)
    loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="team_delete")
    await ensure_rotation_leader_or_admin(ctx=rotation_ctx, rotation=loaded, actor=actor, action="team_delete")
    resolved_team = resolve_rotation_team(
        teams=loaded.teams,
        raw_team=team,
    )

    # Pre-check the running last-slotted-team guard so users get immediate feedback before confirming.
    target_slot_count = len(resolved_team.slots)
    total_slots = sum(len(item.slots) for item in loaded.teams)
    if loaded.status is RotationStatus.RUNNING and target_slot_count > 0 and total_slots == target_slot_count:
        raise RotationError.last_slotted_team_running(
            team_name=resolved_team.name,
            alias=loaded.party.alias,
        )

    return TeamDeleteContext(
        rotation=loaded,
        team=resolved_team,
        slot_count=target_slot_count,
    )


async def delete_rotation_team(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
    team_id: UUIDInput,
) -> DeleteRotationTeamOutcome:
    """Deletes a rotation team under lock while enforcing the running last-slotted-team guard."""
    rotation_ctx = to_rotation_ctx(ctx=ctx)

    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="team_delete")
        await ensure_rotation_leader_or_admin(ctx=rotation_ctx, rotation=loaded, actor=actor, action="team_delete")
        resolved_team = resolve_rotation_team(
            teams=loaded.teams,
            raw_team=TeamRef.by_id(team_id),
        )

        locked_now = resolve_now(curr_time=rotation_ctx.curr_time)
        try:
            res = await delete_rotation_team_record(
                rotation_id=loaded.id,
                server_id=rotation_ctx.guild_id,
                team_id=resolved_team.id,
                curr_time=locked_now,
            )
        except RotationLastSlotGuardError as err:
            raise RotationError.last_slotted_team_running(
                team_name=resolved_team.name,
                alias=loaded.party.alias,
            ) from err

        if res is None:
            raise RotationError.team_not_found(
                team_name=resolved_team.name,
                alias=loaded.party.alias,
            )

        # Removing a slotted team frees its former holders to cover other open slots.
        updated = res.rotation
        if res.deleted_slot_count > 0:
            updated = await recompute_rotation_if_running_locked(
                ctx=rotation_ctx,
                rotation=updated,
                now_utc=locked_now,
            )

    return DeleteRotationTeamOutcome(
        rotation=updated,
        deleted_team=res.deleted_team,
        deleted_slot_count=res.deleted_slot_count,
    )


async def load_team_autocomplete_candidates(
    *,
    ctx: GuildContext,
    channel_id: int,
    user: discord.User | discord.Member | None = None,
    scope: RotationChannelAutocompleteScope = "all",
    query: str = "",
    limit: int = MAX_ROTATION_TEAMS,
) -> list[TeamAutocompleteCandidate]:
    """Returns matching team autocomplete candidates for a bound rotation channel."""
    effective_limit = validate_channel_autocomplete_args(
        user=user,
        scope=scope,
        limit=limit,
        max_limit=MAX_ROTATION_TEAMS,
    )

    # Fast-exit when the channel is not bound to a rotation in the server's channel binding cache.
    binding = await get_cached_channel_binding(server_id=ctx.guild_id, channel_id=channel_id)
    if binding is None or not binding.is_rotation:
        return []

    leader_user_id = await resolve_channel_autocomplete_leader_id(
        ctx=ctx,
        user=user,
        scope=scope,
    )
    entries = await search_rotation_teams_autocomplete(
        server_id=ctx.guild_id,
        channel_id=channel_id,
        query=query,
        limit=effective_limit,
        leader_user_id=leader_user_id,
    )
    return [
        TeamAutocompleteCandidate(
            team_id=entry.team_id,
            name=entry.name,
            sort_order=entry.sort_order,
        )
        for entry in entries
    ]
