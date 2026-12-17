"""Slot and priority management services for rotations (add, rename, delete, priorities, autocomplete, inspector)."""

from collections.abc import Mapping, Sequence
from uuid import UUID

import discord

from data.common.errors import (
    DuplicateRecordError,
    RotationLastSlotGuardError,
    RotationPriorityNonMemberError,
    RotationSlotCapacityError,
    RotationSlotPriorityCapacityError,
)
from data.common.types import UUIDInput
from data.rotation.cache import get_cached_channel_binding
from data.rotation.constants import (
    MAX_SLOT_PRIORITIES,
    MAX_TEAM_SLOTS,
    RotationStatus,
)
from data.rotation.mutations.teams_slots import create_rotation_slot, set_rotation_slot_priorities
from data.rotation.mutations.teams_slots import delete_rotation_slot as delete_rotation_slot_record
from data.rotation.mutations.teams_slots import rename_rotation_slot as rename_rotation_slot_record
from data.rotation.queries import (
    get_rotation_team_inspector,
    search_rotation_slots_autocomplete,
)
from services.common import resolve_now
from services.context import GuildContext, UserTarget, resolve_user_target_id
from services.rotation.errors import RotationError
from services.rotation.rotations import (
    ensure_rotation_leader_or_admin,
    load_rotation,
    normalize_rotation_lookup_args,
    raise_rotation_not_found,
    resolve_channel_autocomplete_leader_id,
    to_rotation_ctx,
    validate_channel_autocomplete_args,
)
from services.rotation.scheduling import recompute_rotation_if_running_locked
from services.rotation.types import (
    CreateRotationSlotOutcome,
    DeleteRotationSlotOutcome,
    RenameRotationSlotOutcome,
    RotationActionContext,
    RotationChannelAutocompleteScope,
    RotationRef,
    RotationTeamInspectorData,
    SlotAutocompleteResult,
    SlotDeleteContext,
    SlotPriorityEditorData,
    SlotRef,
    TeamRef,
    UpdateSlotPrioritiesOutcome,
)
from services.rotation.validation import (
    find_rotation_team_and_slot,
    resolve_rotation_slot,
    resolve_rotation_team,
    validate_rotation_slot_name,
)
from utils.user import is_bot_or_system_user, resolve_display_names


async def _resolve_guild_display_names(
    *,
    ctx: RotationActionContext,
    user_ids: Sequence[int],
    existing: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Resolves display names for `user_ids` using `ctx.guild` or `ctx.bot.get_guild` fallback."""
    resolved_guild = ctx.resolve_guild()
    return await resolve_display_names(
        guild=resolved_guild,
        bot=ctx.bot,
        user_ids=user_ids,
        existing=existing,
    )


async def add_rotation_slot(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
    name: str,
    team: TeamRef | str | None = None,
) -> CreateRotationSlotOutcome:
    """Adds a new named slot to a rotation team after leader/admin authorization and team resolution."""
    validated_name = validate_rotation_slot_name(name=name)
    rotation_ctx = to_rotation_ctx(ctx=ctx)

    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="slot_add")
        await ensure_rotation_leader_or_admin(ctx=rotation_ctx, rotation=loaded, actor=actor, action="slot_add")

        # Require an explicit team when 2+ teams exist, auto-target the sole team when 1 exists, and reject 0 teams.
        if not loaded.teams:
            raise RotationError.no_teams_configured(alias=loaded.party.alias)
        if len(loaded.teams) == 1:
            target_team = loaded.teams[0] if team is None else resolve_rotation_team(teams=loaded.teams, raw_team=team)
        else:
            if team is None:
                raise RotationError.team_required_multi_team(
                    alias=loaded.party.alias,
                    available_team_names=tuple(item.name for item in loaded.teams),
                )
            target_team = resolve_rotation_team(teams=loaded.teams, raw_team=team)

        locked_now = resolve_now(curr_time=rotation_ctx.curr_time)
        try:
            res = await create_rotation_slot(
                rotation_id=loaded.id,
                server_id=rotation_ctx.guild_id,
                team_id=target_team.id,
                name=validated_name,
                curr_time=locked_now,
            )
        except DuplicateRecordError as err:
            raise RotationError.slot_already_exists(
                slot_name=validated_name,
                team_name=target_team.name,
                alias=loaded.party.alias,
            ) from err
        except RotationSlotCapacityError as err:
            raise RotationError.slot_capacity_reached(
                team_name=target_team.name,
                alias=loaded.party.alias,
                max_slots=err.max_slots,
                current_count=err.current_count,
            ) from err

        if res is None:
            raise RotationError.team_not_found(
                team_name=target_team.name,
                alias=loaded.party.alias,
            )

        updated = await recompute_rotation_if_running_locked(
            ctx=rotation_ctx,
            rotation=res.rotation,
            now_utc=locked_now,
        )
        updated_team, updated_slot = find_rotation_team_and_slot(
            rotation=updated,
            fallback_team=res.team,
            fallback_slot=res.slot,
        )

    return CreateRotationSlotOutcome(
        rotation=updated,
        team=updated_team,
        slot=updated_slot,
    )


async def rename_rotation_slot(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
    slot: SlotRef | str,
    new_name: str,
    team: TeamRef | str | None = None,
) -> RenameRotationSlotOutcome:
    """Renames an existing rotation slot (including case-only renames) after leader/admin authorization."""
    validated_name = validate_rotation_slot_name(name=new_name)
    rotation_ctx = to_rotation_ctx(ctx=ctx)

    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="slot_rename")
        await ensure_rotation_leader_or_admin(ctx=rotation_ctx, rotation=loaded, actor=actor, action="slot_rename")
        resolved_team, resolved_slot = resolve_rotation_slot(
            teams=loaded.teams,
            raw_slot=slot,
            raw_team=team,
        )

        # Return immediately without writing when the slot already has the exact target name.
        if resolved_slot.name == validated_name:
            return RenameRotationSlotOutcome(
                rotation=loaded,
                team=resolved_team,
                slot=resolved_slot,
                previous_name=resolved_slot.name,
                changed=False,
            )

        try:
            res = await rename_rotation_slot_record(
                rotation_id=loaded.id,
                server_id=rotation_ctx.guild_id,
                slot_id=resolved_slot.id,
                name=validated_name,
                curr_time=resolve_now(curr_time=rotation_ctx.curr_time),
            )
        except DuplicateRecordError as err:
            raise RotationError.slot_already_exists(
                slot_name=validated_name,
                team_name=resolved_team.name,
                alias=loaded.party.alias,
            ) from err

        if res is None:
            raise RotationError.slot_not_found(
                slot_name=resolved_slot.name,
                team_name=resolved_team.name,
                alias=loaded.party.alias,
            )

    return RenameRotationSlotOutcome(
        rotation=res.rotation,
        team=res.team,
        slot=res.slot,
        previous_name=res.previous_name,
        changed=(res.slot.name != res.previous_name),
    )


async def prepare_slot_delete(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
    slot: SlotRef | str,
    team: TeamRef | str | None = None,
) -> SlotDeleteContext:
    """Resolves a slot and pre-checks the running last-slot guard before delete confirmation."""
    rotation_ctx = to_rotation_ctx(ctx=ctx)
    loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="slot_delete")
    await ensure_rotation_leader_or_admin(ctx=rotation_ctx, rotation=loaded, actor=actor, action="slot_delete")
    resolved_team, resolved_slot = resolve_rotation_slot(
        teams=loaded.teams,
        raw_slot=slot,
        raw_team=team,
    )

    # Pre-check the running last-slot guard so users get immediate feedback before confirming.
    total_slots = sum(len(item.slots) for item in loaded.teams)
    if loaded.status is RotationStatus.RUNNING and total_slots <= 1:
        raise RotationError.last_slot_running(
            slot_name=resolved_slot.name,
            team_name=resolved_team.name,
            alias=loaded.party.alias,
        )

    return SlotDeleteContext(
        rotation=loaded,
        team=resolved_team,
        slot=resolved_slot,
        priority_count=len(resolved_slot.priorities),
    )


async def delete_rotation_slot(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
    slot_id: UUIDInput,
) -> DeleteRotationSlotOutcome:
    """Deletes a rotation slot under lock while enforcing the running last-slot guard."""
    rotation_ctx = to_rotation_ctx(ctx=ctx)

    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="slot_delete")
        await ensure_rotation_leader_or_admin(ctx=rotation_ctx, rotation=loaded, actor=actor, action="slot_delete")
        resolved_team, resolved_slot = resolve_rotation_slot(
            teams=loaded.teams,
            raw_slot=SlotRef.by_id(slot_id),
        )
        priority_count = len(resolved_slot.priorities)

        locked_now = resolve_now(curr_time=rotation_ctx.curr_time)
        try:
            res = await delete_rotation_slot_record(
                rotation_id=loaded.id,
                server_id=rotation_ctx.guild_id,
                slot_id=resolved_slot.id,
                curr_time=locked_now,
            )
        except RotationLastSlotGuardError as err:
            raise RotationError.last_slot_running(
                slot_name=resolved_slot.name,
                team_name=resolved_team.name,
                alias=loaded.party.alias,
            ) from err

        if res is None:
            raise RotationError.slot_not_found(
                slot_name=resolved_slot.name,
                team_name=resolved_team.name,
                alias=loaded.party.alias,
            )

        updated = await recompute_rotation_if_running_locked(
            ctx=rotation_ctx,
            rotation=res.rotation,
            now_utc=locked_now,
        )
        updated_team = next((item for item in updated.teams if item.id == res.team.id), res.team)

    return DeleteRotationSlotOutcome(
        rotation=updated,
        team=updated_team,
        deleted_slot=res.deleted_slot,
        deleted_priority_count=priority_count,
    )


async def load_slot_priority_editor(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
    slot: SlotRef | str,
    team: TeamRef | str | None = None,
    existing_display_names: Mapping[str, str] | None = None,
) -> SlotPriorityEditorData:
    """Loads a slot's current priority pool and display names for the leader priority editor."""
    rotation_ctx = to_rotation_ctx(ctx=ctx)
    loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="slot_priority")
    await ensure_rotation_leader_or_admin(ctx=rotation_ctx, rotation=loaded, actor=actor, action="slot_priority")
    resolved_team, resolved_slot = resolve_rotation_slot(
        teams=loaded.teams,
        raw_slot=slot,
        raw_team=team,
    )
    priority_user_ids = tuple(resolved_slot.priority_user_ids)
    display_names = await _resolve_guild_display_names(
        ctx=rotation_ctx,
        user_ids=priority_user_ids,
        existing=existing_display_names,
    )
    return SlotPriorityEditorData(
        rotation=loaded,
        team=resolved_team,
        slot=resolved_slot,
        priority_user_ids=priority_user_ids,
        display_names=display_names,
    )


async def update_slot_priorities(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
    slot_id: UUIDInput,
    user_ids: Sequence[UserTarget],
    existing_display_names: Mapping[str, str] | None = None,
) -> UpdateSlotPrioritiesOutcome:
    """Replaces a slot's priority member pool after rejecting bots, capacity overflow, and non-members."""
    deduped_ids: list[int] = []
    seen_ids: set[int] = set()
    for target in user_ids:
        if not isinstance(target, int) and is_bot_or_system_user(target):
            raise RotationError.bot_target(user=target, action="slot_priority")
        resolved_id = resolve_user_target_id(target=target)
        if resolved_id not in seen_ids:
            seen_ids.add(resolved_id)
            deduped_ids.append(resolved_id)

    if len(deduped_ids) > MAX_SLOT_PRIORITIES:
        raise RotationError.priority_capacity_reached(
            max_priorities=MAX_SLOT_PRIORITIES,
            requested_count=len(deduped_ids),
        )

    rotation_ctx = to_rotation_ctx(ctx=ctx)

    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="slot_priority")
        await ensure_rotation_leader_or_admin(ctx=rotation_ctx, rotation=loaded, actor=actor, action="slot_priority")
        resolved_team, resolved_slot = resolve_rotation_slot(
            teams=loaded.teams,
            raw_slot=SlotRef.by_id(slot_id),
        )

        locked_now = resolve_now(curr_time=rotation_ctx.curr_time)
        try:
            res = await set_rotation_slot_priorities(
                rotation_id=loaded.id,
                server_id=rotation_ctx.guild_id,
                slot_id=resolved_slot.id,
                user_ids=deduped_ids,
                curr_time=locked_now,
            )
        except RotationPriorityNonMemberError as err:
            raise RotationError.priority_not_roster_member(
                user_ids=err.non_member_user_ids,
                slot_name=resolved_slot.name,
                team_name=resolved_team.name,
                alias=loaded.party.alias,
            ) from err
        except RotationSlotPriorityCapacityError as err:
            raise RotationError.priority_capacity_reached(
                slot_name=resolved_slot.name,
                team_name=resolved_team.name,
                alias=loaded.party.alias,
                max_priorities=err.max_priorities,
                requested_count=err.requested_count,
            ) from err

        if res is None:
            raise RotationError.slot_not_found(
                slot_name=resolved_slot.name,
                team_name=resolved_team.name,
                alias=loaded.party.alias,
            )

        updated = res.rotation
        if set(res.priority_user_ids) != set(res.previous_priority_user_ids):
            updated = await recompute_rotation_if_running_locked(
                ctx=rotation_ctx,
                rotation=updated,
                now_utc=locked_now,
            )

        updated_team, updated_slot = find_rotation_team_and_slot(
            rotation=updated,
            fallback_team=resolved_team,
            fallback_slot=res.slot,
        )

    display_names = await _resolve_guild_display_names(
        ctx=rotation_ctx,
        user_ids=res.priority_user_ids,
        existing=existing_display_names,
    )
    return UpdateSlotPrioritiesOutcome(
        rotation=updated,
        team=updated_team,
        slot=updated_slot,
        priority_user_ids=res.priority_user_ids,
        previous_priority_user_ids=res.previous_priority_user_ids,
        display_names=display_names,
    )


async def load_slot_autocomplete_candidates(
    *,
    ctx: GuildContext,
    channel_id: int,
    user: discord.User | discord.Member | None = None,
    scope: RotationChannelAutocompleteScope = "all",
    query: str = "",
    limit: int = MAX_TEAM_SLOTS,
) -> SlotAutocompleteResult:
    """Returns matching slot autocomplete candidates for a bound rotation channel."""
    effective_limit = validate_channel_autocomplete_args(
        user=user,
        scope=scope,
        limit=limit,
        max_limit=MAX_TEAM_SLOTS,
    )

    # Fast-exit when the channel is not bound to a rotation in the server's channel binding cache.
    binding = await get_cached_channel_binding(server_id=ctx.guild_id, channel_id=channel_id)
    if binding is None or not binding.is_rotation:
        return SlotAutocompleteResult(is_multi_team=False, entries=())

    leader_user_id = await resolve_channel_autocomplete_leader_id(
        ctx=ctx,
        user=user,
        scope=scope,
    )
    total_team_count, entries = await search_rotation_slots_autocomplete(
        server_id=ctx.guild_id,
        channel_id=channel_id,
        query=query,
        limit=effective_limit,
        leader_user_id=leader_user_id,
    )
    return SlotAutocompleteResult(
        is_multi_team=(total_team_count > 1),
        entries=tuple(entries),
    )


async def load_rotation_team_inspector(
    *,
    ctx: GuildContext,
    rotation: RotationRef,
    team_id: UUIDInput,
    existing_display_names: Mapping[str, str] | None = None,
) -> RotationTeamInspectorData:
    """Loads a rotation summary, single-team slot summaries, and relevant display names for the team inspector."""
    rotation_ctx = to_rotation_ctx(ctx=ctx)
    now_utc = resolve_now(curr_time=rotation_ctx.curr_time)
    rotation_oid, validated_alias, channel_id = normalize_rotation_lookup_args(rotation=rotation)

    try:
        target_team_id = team_id if isinstance(team_id, UUID) else UUID(str(team_id))
    except ValueError as err:
        # Still confirm whether the rotation itself exists so missing rotations surface ROTATION_NOT_FOUND.
        summary_check = await get_rotation_team_inspector(
            server_id=rotation_ctx.guild_id,
            team_id=UUID(int=0),
            rotation_id=rotation_oid,
            alias=validated_alias,
            channel_id=channel_id,
            as_of_utc=now_utc,
        )
        if summary_check is None:
            raise_rotation_not_found(
                rotation=rotation,
                normalized_alias=validated_alias,
                action="view",
            )
        raise RotationError.team_not_found(alias=summary_check.summary.alias) from err

    snapshot = await get_rotation_team_inspector(
        server_id=rotation_ctx.guild_id,
        team_id=target_team_id,
        rotation_id=rotation_oid,
        alias=validated_alias,
        channel_id=channel_id,
        as_of_utc=now_utc,
    )
    if snapshot is None:
        raise_rotation_not_found(
            rotation=rotation,
            normalized_alias=validated_alias,
            action="view",
        )
    if snapshot.team is None:
        raise RotationError.team_not_found(
            team_name=snapshot.missing_team_name,
            alias=snapshot.summary.alias,
        )

    # Resolve display names for leaders, the inspected team's slot holders, and any inline slots
    # when total configured slots fit inline (so caller fallbacks to Overview stay hydrated).
    user_ids: list[int] = list(snapshot.summary.leader_ids)
    for slot in snapshot.slots:
        if slot.seeded_user_id is not None:
            user_ids.append(slot.seeded_user_id)
        if slot.active_user_id is not None:
            user_ids.append(slot.active_user_id)
    if snapshot.summary.slot_count <= MAX_TEAM_SLOTS:
        for team_item in snapshot.summary.teams:
            for slot in team_item.slots:
                if slot.seeded_user_id is not None:
                    user_ids.append(slot.seeded_user_id)
                if slot.active_user_id is not None:
                    user_ids.append(slot.active_user_id)

    display_names = await _resolve_guild_display_names(
        ctx=rotation_ctx,
        user_ids=tuple(dict.fromkeys(user_ids)),
        existing=existing_display_names,
    )
    return RotationTeamInspectorData(
        summary=snapshot.summary,
        team=snapshot.team,
        slots=snapshot.slots,
        display_names=display_names,
    )
