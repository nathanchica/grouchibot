import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import replace

import discord

from data.classicrank.validators import normalize_classicrank_character_name_key
from data.common.errors import PartyCapacityError
from data.metrics.constants import MetricName
from data.party.constants import PartyAccess, PartyMembershipType
from data.party.models import PartyMember
from data.rotation.constants import DEFAULT_ROTATION_MEMBERS_PAGE_SIZE
from data.rotation.models import Rotation
from data.rotation.mutations import create_rotation_members, remove_rotation_member
from data.rotation.queries import get_rotation_members, get_rotation_summary
from data.user_characters.queries import get_first_user_characters
from services.classicrank.snapshots import load_cached_classicrank_characters
from services.classicrank.warmup import schedule_classicrank_warmup
from services.common import resolve_now
from services.context import GuildContext, UserTarget, resolve_user_target_id
from services.metrics import resolve_metric_user_type
from services.party.common import is_actor_server_admin
from services.party.role_sync import MemberRoleSyncSpec, merge_role_warnings, sync_party_role_for_users
from services.party.types import PartyRoleWarningCode
from services.rotation.errors import RotationError
from services.rotation.prerequisites import evaluate_rotation_prerequisites
from services.rotation.rotations import (
    ensure_rotation_leader_or_admin,
    load_rotation,
    normalize_rotation_lookup_args,
    raise_rotation_not_found,
    to_role_sync_ctx,
    to_rotation_ctx,
)
from services.rotation.scheduling import recompute_rotation_if_running_locked
from services.rotation.types import (
    AddRotationMembersOutcome,
    IneligibleRotationMember,
    JoinRotationResult,
    LeaveRotationResult,
    RemoveRotationMemberOutcome,
    RotationMembersViewData,
    RotationRef,
    RotationRosterMemberEntry,
)
from services.rotation.validation import resolve_rotation_guild_member_targets
from utils.metrics import increment_metric
from utils.user import is_bot_or_system_user, resolve_display_names


def _find_permanent_member(*, rotation: Rotation, user_id: int) -> PartyMember | None:
    """Returns the permanent `PartyMember` row for `user_id`, or `None` if absent."""
    return next(
        (
            member
            for member in rotation.party.members
            if member.user_id == user_id and member.membership_type == PartyMembershipType.PERMANENT
        ),
        None,
    )


async def load_rotation_members_page(
    *,
    ctx: GuildContext,
    rotation: RotationRef,
    page: int = 0,
    page_size: int = DEFAULT_ROTATION_MEMBERS_PAGE_SIZE,
    leaders_first: bool = True,
    viewer_id: int | None = None,
    existing_display_names: Mapping[str, str] | None = None,
) -> RotationMembersViewData:
    """Loads one paginated roster slice enriched with display names, first characters, and cached levels."""
    if isinstance(page_size, bool) or page_size <= 0:
        raise ValueError("page_size must be positive")

    rotation_oid, validated_alias, channel_id = normalize_rotation_lookup_args(rotation=rotation)
    summary = await get_rotation_summary(
        server_id=ctx.guild_id,
        rotation_id=rotation_oid,
        alias=validated_alias,
        channel_id=channel_id,
        member_user_id=viewer_id,
    )
    if summary is None:
        raise_rotation_not_found(
            rotation=rotation,
            normalized_alias=validated_alias,
            action="view",
        )

    members_page = await get_rotation_members(
        server_id=ctx.guild_id,
        rotation_id=summary.rotation_id,
        page=page,
        page_size=page_size,
        leaders_first=leaders_first,
    )
    if members_page is None:
        raise_rotation_not_found(
            rotation=rotation,
            normalized_alias=validated_alias,
            action="view",
        )

    target_user_ids = [member.user_id for member in members_page.members]
    resolved_guild = ctx.resolve_guild()
    display_names, first_chars = await asyncio.gather(
        resolve_display_names(
            guild=resolved_guild,
            bot=ctx.bot,
            user_ids=target_user_ids,
            existing=existing_display_names,
        ),
        get_first_user_characters(user_ids=target_user_ids),
    )

    cached_cr_by_key = await load_cached_classicrank_characters(
        character_names=[char.name for char in first_chars.values()],
        log_context=f"rotation {summary.rotation_id} in server {ctx.guild_id}",
    )

    leader_set = set(summary.leader_ids)
    entries: list[RotationRosterMemberEntry] = []
    for member in members_page.members:
        char = first_chars.get(member.user_id)
        char_name = char.name if char is not None else None
        cr_record = (
            cached_cr_by_key.get(normalize_classicrank_character_name_key(name=char_name))
            if char_name is not None
            else None
        )
        cr_dto = cr_record.to_character() if cr_record is not None else None
        entries.append(
            RotationRosterMemberEntry(
                member=member,
                display_name=display_names.get(str(member.user_id), f"User {member.user_id}"),
                is_leader=(member.user_id in leader_set),
                character_name=char_name,
                character_level=cr_dto.level if cr_dto is not None else None,
                classicrank_character=cr_dto,
            )
        )

    return RotationMembersViewData(
        summary=replace(summary, member_count=members_page.total_count),
        page=members_page,
        entries=tuple(entries),
        display_names=display_names,
    )


async def join_server_rotation(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
) -> JoinRotationResult:
    """Validates access and all 3 prerequisites, adds `actor` to the roster, and assigns `Rotation-<alias>`."""
    rotation_ctx = to_rotation_ctx(ctx=ctx)
    actor_id = actor.id

    # Validate membership, access, prerequisites, and persist the join under the server lock.
    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="join")
        if _find_permanent_member(rotation=loaded, user_id=actor_id) is not None:
            raise RotationError.already_member(alias=loaded.party.alias, user_id=actor_id)
        if (
            loaded.party.access == PartyAccess.PRIVATE
            and actor_id not in loaded.party.leader_ids
            and not await is_actor_server_admin(ctx=rotation_ctx, actor=actor)
        ):
            raise RotationError.private_join(alias=loaded.party.alias)

        locked_now = resolve_now(curr_time=rotation_ctx.curr_time)
        prereqs = await evaluate_rotation_prerequisites(user_ids=(actor_id,), curr_time=locked_now)
        check = prereqs[actor_id]
        if not check.is_eligible:
            raise RotationError.prerequisites_not_met(
                alias=loaded.party.alias,
                user_id=actor_id,
                missing_prerequisites=check.missing,
            )

        try:
            res = await create_rotation_members(
                rotation_id=loaded.id,
                server_id=rotation_ctx.guild_id,
                user_ids=(actor_id,),
                curr_time=locked_now,
            )
        except PartyCapacityError as err:
            raise RotationError.capacity_reached(
                alias=loaded.party.alias,
                max_members=err.max_members,
                current_count=err.current_count,
                requested_count=err.requested_count,
            ) from err

        if res is None:
            raise_rotation_not_found(rotation=rotation, action="join")
        updated = await recompute_rotation_if_running_locked(
            ctx=rotation_ctx,
            rotation=res.rotation,
            now_utc=locked_now,
        )

    # Assign the Discord role, warm ClassicRank, and record metrics outside the server lock.

    joined_member = _find_permanent_member(rotation=updated, user_id=actor_id)
    if joined_member is None:
        raise RuntimeError(f"Joined member '{actor_id}' missing from updated rotation '{updated.party.alias}'")

    assign_warnings: tuple[PartyRoleWarningCode, ...] = ()
    if rotation_ctx.guild is not None and updated.party.role_id is not None:
        assign_warnings = await sync_party_role_for_users(
            ctx=to_role_sync_ctx(ctx=rotation_ctx),
            spec=MemberRoleSyncSpec(
                party_id=updated.id,
                fallback_role_id=updated.party.role_id,
                user_ids=(actor_id,),
                expected_member=True,
                reason=f"Joined rotation '{updated.party.alias}'",
                members_by_id={actor_id: actor} if isinstance(actor, discord.Member) else None,
            ),
        )

    assert check.active_character_name is not None
    schedule_classicrank_warmup(
        character_names=(check.active_character_name,),
        curr_time=locked_now,
        log_context=f"server {rotation_ctx.guild_id}",
    )

    increment_metric(
        server_id=rotation_ctx.guild_id,
        metric_key=MetricName.ROTATION_MEMBER_JOINED,
        user_type=resolve_metric_user_type(guild_id=rotation_ctx.guild_id, user=actor),
    )
    return JoinRotationResult(
        rotation=updated,
        member=joined_member,
        active_character_name=check.active_character_name,
        role_warnings=merge_role_warnings(assign_warnings),
    )


async def leave_server_rotation(
    *,
    ctx: GuildContext,
    actor: UserTarget,
    rotation: RotationRef,
) -> LeaveRotationResult:
    """Removes `actor` via the shared transactional cleanup helper and unassigns `Rotation-<alias>`."""
    rotation_ctx = to_rotation_ctx(ctx=ctx)
    actor_id = resolve_user_target_id(target=actor)

    # Verify membership and run transactional roster/priority/shift cleanup under the server lock.
    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="leave")
        if _find_permanent_member(rotation=loaded, user_id=actor_id) is None:
            raise RotationError.not_member(alias=loaded.party.alias, user_id=actor_id, action="leave")

        locked_now = resolve_now(curr_time=rotation_ctx.curr_time)
        res = await remove_rotation_member(
            rotation_id=loaded.id,
            server_id=rotation_ctx.guild_id,
            user_id=actor_id,
            curr_time=locked_now,
        )
        if res is None:
            raise_rotation_not_found(rotation=rotation, action="leave")
        # Recompute unlocked >= 15m blocks so newly vacated future slots get covered while < 15m gaps stay OPEN.
        updated = await recompute_rotation_if_running_locked(
            ctx=rotation_ctx,
            rotation=res.rotation,
            now_utc=locked_now,
        )

    # Unassign the Discord role outside the server lock.

    unassign_warnings: tuple[PartyRoleWarningCode, ...] = ()
    if rotation_ctx.guild is not None and updated.party.role_id is not None:
        unassign_warnings = await sync_party_role_for_users(
            ctx=to_role_sync_ctx(ctx=rotation_ctx),
            spec=MemberRoleSyncSpec(
                party_id=updated.id,
                fallback_role_id=updated.party.role_id,
                user_ids=(actor_id,),
                expected_member=False,
                reason=f"Left rotation '{updated.party.alias}'",
                members_by_id={actor_id: actor} if isinstance(actor, discord.Member) else None,
            ),
        )

    increment_metric(
        server_id=rotation_ctx.guild_id,
        metric_key=MetricName.ROTATION_MEMBER_LEFT,
        user_type=resolve_metric_user_type(guild_id=rotation_ctx.guild_id, user=actor),
    )
    return LeaveRotationResult(
        rotation=updated,
        priorities_deleted=res.priorities_deleted,
        cleared_seed_slot_ids=res.cleared_seed_slot_ids,
        vacated_shifts=res.vacated_shifts,
        role_warnings=merge_role_warnings(unassign_warnings),
    )


async def add_members_to_rotation(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
    targets: Sequence[discord.Member],
) -> AddRotationMembersOutcome:
    """Validates 3 prerequisites per target, adds eligible guild members, and assigns `Rotation-<alias>`."""
    deduped_ids, targets_by_id = resolve_rotation_guild_member_targets(
        targets=targets,
        guild_id=ctx.guild_id,
        action="member_add",
    )
    rotation_ctx = to_rotation_ctx(ctx=ctx)

    # Check permissions, partition existing vs eligible targets, and insert new members under the server lock.
    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="member_add")
        await ensure_rotation_leader_or_admin(ctx=rotation_ctx, rotation=loaded, actor=actor, action="member_add")

        existing_member_ids = {
            member.user_id for member in loaded.party.members if member.membership_type == PartyMembershipType.PERMANENT
        }
        already_member_ids = tuple(uid for uid in deduped_ids if uid in existing_member_ids)
        candidate_ids = tuple(uid for uid in deduped_ids if uid not in existing_member_ids)

        locked_now = resolve_now(curr_time=rotation_ctx.curr_time)
        prereqs = await evaluate_rotation_prerequisites(user_ids=candidate_ids, curr_time=locked_now)

        eligible_ids: list[int] = []
        ineligible_members: list[IneligibleRotationMember] = []
        active_character_names: dict[int, str] = {}
        for uid in candidate_ids:
            check = prereqs[uid]
            if check.is_eligible:
                eligible_ids.append(uid)
                if check.active_character_name is not None:
                    active_character_names[uid] = check.active_character_name
            else:
                ineligible_members.append(
                    IneligibleRotationMember(
                        user_id=uid,
                        missing_prerequisites=check.missing,
                    )
                )

        if not eligible_ids:
            updated = loaded
            added_user_ids: tuple[int, ...] = ()
        else:
            try:
                res = await create_rotation_members(
                    rotation_id=loaded.id,
                    server_id=rotation_ctx.guild_id,
                    user_ids=eligible_ids,
                    curr_time=locked_now,
                )
            except PartyCapacityError as err:
                raise RotationError.capacity_reached(
                    alias=loaded.party.alias,
                    max_members=err.max_members,
                    current_count=err.current_count,
                    requested_count=err.requested_count,
                ) from err

            if res is None:
                raise_rotation_not_found(rotation=rotation, action="member_add")
            updated = res.rotation
            added_user_ids = res.created_user_ids
            if added_user_ids:
                updated = await recompute_rotation_if_running_locked(
                    ctx=rotation_ctx,
                    rotation=updated,
                    now_utc=locked_now,
                )

    # Sync Discord roles, warm ClassicRank, and record metrics outside the server lock.

    added_character_names = {
        uid: active_character_names[uid] for uid in added_user_ids if uid in active_character_names
    }
    assign_warnings: tuple[PartyRoleWarningCode, ...] = ()
    if rotation_ctx.guild is not None and updated.party.role_id is not None and added_user_ids:
        assign_warnings = await sync_party_role_for_users(
            ctx=to_role_sync_ctx(ctx=rotation_ctx),
            spec=MemberRoleSyncSpec(
                party_id=updated.id,
                fallback_role_id=updated.party.role_id,
                user_ids=added_user_ids,
                expected_member=True,
                reason=f"Added to rotation '{updated.party.alias}'",
                members_by_id=targets_by_id,
            ),
        )

    if added_character_names:
        schedule_classicrank_warmup(
            character_names=list(added_character_names.values()),
            curr_time=locked_now,
            log_context=f"server {rotation_ctx.guild_id}",
        )

    if added_user_ids:
        increment_metric(
            server_id=rotation_ctx.guild_id,
            metric_key=MetricName.ROTATION_MEMBER_ADDED,
            user_type=resolve_metric_user_type(guild_id=rotation_ctx.guild_id, user=actor),
            delta=len(added_user_ids),
        )

    return AddRotationMembersOutcome(
        rotation=updated,
        added_user_ids=added_user_ids,
        already_member_user_ids=already_member_ids,
        ineligible_members=tuple(ineligible_members),
        active_character_names=added_character_names,
        role_warnings=merge_role_warnings(assign_warnings),
    )


async def remove_member_from_rotation(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
    target: UserTarget,
) -> RemoveRotationMemberOutcome:
    """Removes a roster member (or departed user) via the shared transactional cleanup helper."""
    target_id = resolve_user_target_id(target=target)
    if not isinstance(target, int) and is_bot_or_system_user(target):
        raise RotationError.bot_target(user=target, action="member_remove")

    rotation_ctx = to_rotation_ctx(ctx=ctx)
    # Verify permissions and membership, then run transactional cleanup under the server lock.
    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="member_remove")
        await ensure_rotation_leader_or_admin(ctx=rotation_ctx, rotation=loaded, actor=actor, action="member_remove")
        if _find_permanent_member(rotation=loaded, user_id=target_id) is None:
            raise RotationError.target_not_member(
                alias=loaded.party.alias,
                action="member_remove",
                user_ids=(target_id,),
            )

        locked_now = resolve_now(curr_time=rotation_ctx.curr_time)
        res = await remove_rotation_member(
            rotation_id=loaded.id,
            server_id=rotation_ctx.guild_id,
            user_id=target_id,
            curr_time=locked_now,
        )
        if res is None:
            raise_rotation_not_found(rotation=rotation, action="member_remove")
        updated = await recompute_rotation_if_running_locked(
            ctx=rotation_ctx,
            rotation=res.rotation,
            now_utc=locked_now,
        )

    # Unassign the Discord role outside the server lock.

    unassign_warnings: tuple[PartyRoleWarningCode, ...] = ()
    if rotation_ctx.guild is not None and updated.party.role_id is not None:
        unassign_warnings = await sync_party_role_for_users(
            ctx=to_role_sync_ctx(ctx=rotation_ctx),
            spec=MemberRoleSyncSpec(
                party_id=updated.id,
                fallback_role_id=updated.party.role_id,
                user_ids=(target_id,),
                expected_member=False,
                reason=f"Removed from rotation '{updated.party.alias}'",
                members_by_id={target_id: target} if isinstance(target, discord.Member) else None,
            ),
        )

    increment_metric(
        server_id=rotation_ctx.guild_id,
        metric_key=MetricName.ROTATION_MEMBER_REMOVED,
        user_type=resolve_metric_user_type(guild_id=rotation_ctx.guild_id, user=actor),
    )
    return RemoveRotationMemberOutcome(
        rotation=updated,
        removed_user_id=target_id,
        self_removed=(target_id == actor.id),
        priorities_deleted=res.priorities_deleted,
        cleared_seed_slot_ids=res.cleared_seed_slot_ids,
        vacated_shifts=res.vacated_shifts,
        role_warnings=merge_role_warnings(unassign_warnings),
    )
