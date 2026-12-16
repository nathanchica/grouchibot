"""Shared rotation helpers, read loaders, and rotation lifecycle actions (create, edit, move channel, delete).

Key locking rule: the per-server lock serializes rotation DB writes and stays held across role creation in
`create_server_rotation`, while slower role renames, deletes, and member syncs run outside it under `role_locks`.
"""

import logging
from collections.abc import Mapping
from typing import Final, NoReturn

import discord

from data.common.errors import DuplicateRecordError, PartyChannelAlreadyAssignedError
from data.common.types import UNSET, UnsetType
from data.metrics.constants import MetricName
from data.party.constants import PartyAccess, PartyMembershipType
from data.rotation.constants import DEFAULT_ROTATION_PAGE_SIZE, MAX_TEAM_SLOTS, RotationStatus
from data.rotation.models import Rotation
from data.rotation.mutations import create_rotation, delete_rotation, update_rotation
from data.rotation.queries import get_rotation, get_rotation_summary, get_rotations
from data.rotation.types import RotationListEntry, RotationSlotSummary, RotationSummary, RotationTeamSummary
from services.common import authorize_server_admin, resolve_now
from services.context import GuildContext
from services.metrics import resolve_metric_user_type
from services.party.common import is_actor_server_admin
from services.party.role_sync import (
    merge_role_warnings,
    sync_party_role_delete,
    sync_party_role_rename,
)
from services.party.roles import (
    ROTATION_ROLE_NAME_PREFIX,
    create_party_role,
    delete_party_role,
)
from services.party.types import PartyActionContext, PartyRoleWarningCode
from services.rotation.errors import RotationError
from services.rotation.types import (
    CreateRotationInput,
    CreateRotationResult,
    DeleteRotationResult,
    EditRotationInput,
    EditRotationResult,
    RotationActionContext,
    RotationAutocompleteScope,
    RotationChannelAutocompleteScope,
    RotationDeleteContext,
    RotationEditContext,
    RotationId,
    RotationInfoCardData,
    RotationListViewData,
    RotationRef,
    UpdateRotationChannelResult,
    normalize_rotation_id,
)
from services.rotation.validation import (
    validate_or_resolve_rotation_channel,
    validate_rotation_alias,
)
from utils.metrics import increment_metric
from utils.user import resolve_display_names

MAX_ROTATION_AUTOCOMPLETE_RESULTS: Final[int] = 25

logger = logging.getLogger(__name__)


def to_rotation_ctx(*, ctx: GuildContext) -> RotationActionContext:
    """Returns `ctx` when it is already a `RotationActionContext`, or attaches default rotation locks."""
    if isinstance(ctx, RotationActionContext):
        return ctx
    return RotationActionContext(
        guild_id=ctx.guild_id,
        guild=ctx.guild,
        bot=ctx.bot,
        curr_time=ctx.curr_time,
    )


def to_role_sync_ctx(*, ctx: RotationActionContext) -> PartyActionContext:
    """Adapts a `RotationActionContext` into a `PartyActionContext` for shared Discord role sync helpers."""
    # Use role_locks instead of the main rotation lock so slow Discord role calls do not block DB writes.
    return PartyActionContext(
        guild_id=ctx.guild_id,
        guild=ctx.guild,
        bot=ctx.bot,
        curr_time=ctx.curr_time,
        locks=ctx.role_locks,
    )


def normalize_rotation_lookup_args(*, rotation: RotationRef) -> tuple[RotationId | None, str | None, int | None]:
    """Extracts and validates `(rotation_id, normalized_alias, channel_id)` from a `RotationRef`."""
    if rotation.rotation_id is not None:
        return rotation.rotation_id, None, None
    if rotation.alias is not None:
        return None, validate_rotation_alias(alias=rotation.alias), None
    assert rotation.channel_id is not None
    return None, None, rotation.channel_id


def raise_rotation_not_found(
    *,
    rotation: RotationRef,
    normalized_alias: str | None = None,
    action: str | None = None,
) -> NoReturn:
    """Raises `RotationError.channel_not_bound` or `RotationError.not_found` matching `rotation`."""
    # Channel-based commands expect a different error ("this channel has no rotation") than alias/ID lookups.
    if rotation.channel_id is not None:
        raise RotationError.channel_not_bound(channel_id=rotation.channel_id, action=action)
    resolved_alias = normalized_alias if normalized_alias is not None else rotation.alias
    resolved_id = str(rotation.rotation_id) if rotation.rotation_id is not None else None
    raise RotationError.not_found(alias=resolved_alias, rotation_id=resolved_id)


async def ensure_rotation_leader_or_admin(
    *,
    ctx: GuildContext,
    rotation: Rotation,
    actor: discord.User | discord.Member,
    action: str,
) -> None:
    """Raises `RotationError.permission_denied` unless `actor` is a rotation leader or server admin."""
    # Check rotation leaders in memory first so we skip the server-admin check when possible.
    if actor.id in rotation.party.leader_ids:
        return
    if await is_actor_server_admin(ctx=ctx, actor=actor):
        return
    # Pass is_leaderless so the error message can explain when a rotation currently has no leaders.
    raise RotationError.permission_denied(
        action=action,
        alias=rotation.party.alias,
        is_leaderless=(len(rotation.party.leader_ids) == 0),
    )


async def load_rotation(
    *,
    ctx: RotationActionContext,
    rotation: RotationRef,
    action: str | None = None,
) -> Rotation:
    """Loads a rotation by UUID, alias, or bound channel ID, raising `RotationError` if missing."""
    rotation_oid, validated_alias, channel_id = normalize_rotation_lookup_args(rotation=rotation)
    loaded = await get_rotation(
        server_id=ctx.guild_id,
        rotation_id=rotation_oid,
        alias=validated_alias,
        channel_id=channel_id,
    )
    if loaded is None:
        raise_rotation_not_found(
            rotation=rotation,
            normalized_alias=validated_alias,
            action=action,
        )
    return loaded


def build_rotation_summary(
    *,
    rotation: Rotation,
    member_user_id: int | None = None,
) -> RotationSummary:
    """Builds a `RotationSummary` directly from an in-memory `Rotation` ORM model."""
    # Rotation rosters only include permanent members; ignore any other membership type.
    permanent_member_ids = [
        member.user_id for member in rotation.party.members if member.membership_type == PartyMembershipType.PERMANENT
    ]
    total_slots = sum(len(team.slots) for team in rotation.teams)
    include_inline_slots = total_slots <= MAX_TEAM_SLOTS
    team_summaries = tuple(
        RotationTeamSummary(
            team_id=team.id,
            name=team.name,
            sort_order=team.sort_order,
            slot_count=len(team.slots),
            slots=(
                tuple(
                    RotationSlotSummary(
                        slot_id=slot.id,
                        team_id=team.id,
                        name=slot.name,
                        sort_order=slot.sort_order,
                        seeded_user_id=slot.seeded_user_id,
                        seeded_duration_seconds=slot.seeded_duration_seconds,
                        priority_count=len(slot.priorities),
                    )
                    for slot in team.slots
                )
                if include_inline_slots
                else ()
            ),
            seeded_slot_count=sum(1 for slot in team.slots if slot.seeded_user_id is not None),
        )
        for team in rotation.teams
    )
    channel_id = rotation.party.channel_id
    if channel_id is None:
        raise RuntimeError(f"Rotation '{rotation.party.alias}' is missing bound channel_id")
    return RotationSummary(
        rotation_id=rotation.id,
        server_id=rotation.server_id,
        name=rotation.party.name,
        alias=rotation.party.alias,
        access=rotation.party.access,
        description=rotation.party.description,
        role_id=rotation.party.role_id,
        channel_id=channel_id,
        status=rotation.status,
        horizon_end_utc=rotation.horizon_end_utc,
        sticky_message_id=rotation.sticky_message_id,
        started_at=rotation.started_at,
        leader_ids=tuple(rotation.party.leader_ids),
        member_count=len(permanent_member_ids),
        teams=team_summaries,
        is_member=(member_user_id in permanent_member_ids) if member_user_id is not None else False,
    )


async def load_server_rotations_page(
    *,
    ctx: GuildContext,
    page: int = 0,
    page_size: int = DEFAULT_ROTATION_PAGE_SIZE,
    status: RotationStatus | str | None = None,
) -> RotationListViewData:
    """Loads one alphabetical page of channel-bound rotations for `ctx.guild_id`."""
    list_page = await get_rotations(
        server_id=ctx.guild_id,
        page=page,
        page_size=page_size,
        status=status,
    )
    return RotationListViewData(page=list_page)


async def load_rotation_info_card(
    *,
    ctx: GuildContext,
    rotation: RotationRef,
    viewer_id: int | None = None,
    existing_display_names: Mapping[str, str] | None = None,
) -> RotationInfoCardData:
    """Loads rotation metadata, teams, roster count, and leader display names for `RotationInfoView`."""
    rotation_oid, validated_alias, channel_id = normalize_rotation_lookup_args(rotation=rotation)
    summary = await get_rotation_summary(
        server_id=ctx.guild_id,
        rotation_id=rotation_oid,
        alias=validated_alias,
        channel_id=channel_id,
        member_user_id=viewer_id,
        as_of_utc=resolve_now(curr_time=ctx.curr_time),
    )
    if summary is None:
        raise_rotation_not_found(
            rotation=rotation,
            normalized_alias=validated_alias,
            action="view",
        )

    # Collect leader IDs plus any inline slot holder IDs when inline slot display is active (<= 25 slots).
    user_ids: list[int] = list(summary.leader_ids)
    total_slots = sum(team.slot_count for team in summary.teams)
    if total_slots <= MAX_TEAM_SLOTS:
        for team in summary.teams:
            for slot in team.slots:
                if slot.seeded_user_id is not None:
                    user_ids.append(slot.seeded_user_id)
                if slot.active_user_id is not None:
                    user_ids.append(slot.active_user_id)

    # Fall back to bot.get_guild when ctx.guild is None, and only fetch names needed on the card.
    resolved_guild = ctx.guild if ctx.guild is not None else (ctx.bot.get_guild(ctx.guild_id) if ctx.bot else None)
    display_names = await resolve_display_names(
        guild=resolved_guild,
        bot=ctx.bot,
        user_ids=tuple(dict.fromkeys(user_ids)),
        existing=existing_display_names,
    )
    return RotationInfoCardData(
        summary=summary,
        display_names=display_names,
    )


async def load_rotation_autocomplete_candidates(
    *,
    ctx: GuildContext,
    user: discord.User | discord.Member,
    scope: RotationAutocompleteScope = "all",
    prefix: str = "",
    limit: int = MAX_ROTATION_AUTOCOMPLETE_RESULTS,
    status: RotationStatus | str | None = None,
) -> list[RotationListEntry]:
    """Returns up to 25 matching rotations filtered by command permission scope."""
    if scope not in ("all", "admin"):
        raise ValueError(f"Unsupported rotation autocomplete scope {scope!r}")
    # Hide all autocomplete suggestions from non-admins on admin-only commands like /rotation channel or delete.
    if scope == "admin" and not await is_actor_server_admin(ctx=ctx, actor=user):
        return []

    # Discord rejects autocomplete responses with more than 25 choices, so cap limit here.
    if isinstance(limit, bool) or limit <= 0:
        raise ValueError("limit must be positive")
    effective_limit = min(limit, MAX_ROTATION_AUTOCOMPLETE_RESULTS)

    list_page = await get_rotations(
        server_id=ctx.guild_id,
        page=0,
        page_size=effective_limit,
        alias_prefix=prefix,
        status=status,
    )
    return list(list_page.entries)


def validate_channel_autocomplete_args(
    *,
    user: discord.User | discord.Member | None,
    scope: RotationChannelAutocompleteScope,
    limit: int,
    max_limit: int,
) -> int:
    """Validates channel-scoped autocomplete `scope`, `user`, and `limit`, returning the clamped limit."""
    if scope not in ("all", "leader_or_admin"):
        raise ValueError(f"Unsupported channel autocomplete scope {scope!r}")
    if scope == "leader_or_admin" and user is None:
        raise ValueError("user is required when scope is 'leader_or_admin'")
    if isinstance(limit, bool) or limit <= 0:
        raise ValueError("limit must be positive")
    return min(limit, max_limit)


async def resolve_channel_autocomplete_leader_id(
    *,
    ctx: GuildContext,
    user: discord.User | discord.Member | None,
    scope: RotationChannelAutocompleteScope,
) -> int | None:
    """Returns a `PartyLeader` filter user ID when `scope` requires leader or server admin access."""
    if scope == "all":
        return None
    assert user is not None
    # Server admins can manage every rotation in the guild; non-admins must be a leader of the bound rotation.
    if await is_actor_server_admin(ctx=ctx, actor=user):
        return None
    return user.id


async def create_server_rotation(
    *,
    ctx: GuildContext,
    creator: discord.User | discord.Member,
    channel: object,
    name: str,
    alias: str,
    access: PartyAccess | str = PartyAccess.PUBLIC,
    description: str | None = None,
) -> CreateRotationResult:
    """Verifies admin permissions, validates metadata and channel binding, and creates a rotation and role."""
    rotation_ctx = to_rotation_ctx(ctx=ctx)
    # Step 1: Verify server admin permissions first, then construct CreateRotationInput to validate
    # and normalize all metadata fields, and finally resolve the target channel before locking.
    config = await authorize_server_admin(guild_id=rotation_ctx.guild_id, user=creator)
    params = CreateRotationInput(
        name=name,
        alias=alias,
        access=access,
        description=description,
    )
    target_channel_id = await validate_or_resolve_rotation_channel(ctx=rotation_ctx, channel=channel)

    # Step 2: Hold the per-server lock across rotation creation, Discord role creation, and saving role_id
    # so no other request can join, rename, or delete the rotation before role_id is persisted.
    warnings: list[PartyRoleWarningCode] = []
    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        try:
            rotation = await create_rotation(
                server_id=rotation_ctx.guild_id,
                name=params.name,
                alias=params.alias,
                creator_id=creator.id,
                channel_id=target_channel_id,
                curr_time=resolve_now(curr_time=rotation_ctx.curr_time),
                access=params.access,
                description=params.description,
            )
        except PartyChannelAlreadyAssignedError as err:
            raise RotationError.channel_already_bound(
                channel_id=err.channel_id,
                conflict_alias=err.owner_alias,
                conflict_party_kind=err.owner_party_kind,
            ) from err
        except DuplicateRecordError as err:
            raise RotationError.already_exists(alias=params.alias) from err

        # Step 3: Create the non-mentionable Rotation-<alias> Discord role and save its role_id.
        # Role creation is best-effort: failures produce warnings instead of blocking rotation creation.
        # The creator is set as initial leader (not a roster member), so the role is not assigned to them.
        if rotation_ctx.guild is not None:
            role_result = await create_party_role(
                guild=rotation_ctx.guild,
                alias=rotation.party.alias,
                divider_role_id=config.party_divider_role_id,
                role_prefix=ROTATION_ROLE_NAME_PREFIX,
                mentionable=False,
                reason=f"Created rotation '{rotation.party.alias}'",
            )
            warnings.extend(role_result.warnings)
            if role_result.role_id is not None:
                try:
                    updated = await update_rotation(
                        rotation_id=rotation.id,
                        server_id=rotation_ctx.guild_id,
                        curr_time=rotation.updated_at,
                        role_id=role_result.role_id,
                    )
                    if updated is None:
                        raise RuntimeError(f"Newly created rotation '{rotation.id}' missing during role_id save")
                except Exception:
                    # If saving role_id fails, delete the Discord role and return a warning instead of failing.
                    # Replace any positioning warnings from that deleted role with "role_create_failed".
                    logger.warning(
                        "Failed to persist role_id %s for rotation '%s' (%s) in server %s; rolling back Discord role",
                        role_result.role_id,
                        rotation.party.alias,
                        rotation.id,
                        rotation_ctx.guild_id,
                        exc_info=True,
                    )
                    try:
                        await delete_party_role(
                            guild=rotation_ctx.guild,
                            role_id=role_result.role_id,
                            role=role_result.role,
                            reason=f"Rollback after failed role_id save for rotation '{rotation.party.alias}'",
                        )
                    except Exception:
                        logger.warning(
                            "Failed to roll back Discord role %s for rotation '%s' in server %s",
                            role_result.role_id,
                            rotation.party.alias,
                            rotation_ctx.guild_id,
                            exc_info=True,
                        )
                    warnings = ["role_create_failed"]
                else:
                    rotation = updated

    # Step 4: Record creation metrics outside the lock and return deduplicated warnings.
    increment_metric(
        server_id=rotation_ctx.guild_id,
        metric_key=MetricName.ROTATION_CREATED,
        user_type=resolve_metric_user_type(guild_id=rotation_ctx.guild_id, user=creator),
    )
    return CreateRotationResult(
        rotation=rotation,
        role_warnings=tuple(dict.fromkeys(warnings)),
    )


async def prepare_rotation_edit(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
) -> RotationEditContext:
    """Loads a rotation and verifies leader/admin permission before opening `EditRotationModal`."""
    rotation_ctx = to_rotation_ctx(ctx=ctx)
    loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="edit")
    await ensure_rotation_leader_or_admin(ctx=rotation_ctx, rotation=loaded, actor=actor, action="edit")
    return RotationEditContext(rotation=loaded)


async def edit_server_rotation(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation_id: RotationId | str,
    name: str | UnsetType = UNSET,
    alias: str | UnsetType = UNSET,
    access: PartyAccess | str | UnsetType = UNSET,
    description: str | UnsetType | None = UNSET,
) -> EditRotationResult:
    """Validates metadata edits, enforces leader/admin access, updates the rotation, and renames its role."""
    # Validate and normalize provided fields into EditRotationInput before acquiring the lock;
    # omitted fields stay UNSET while explicit None clears the value.
    params = EditRotationInput(
        name=name,
        alias=alias,
        access=access,
        description=description,
    )
    rotation_ctx = to_rotation_ctx(ctx=ctx)
    rotation_oid = normalize_rotation_id(rotation_id)
    # Update the database record inside the server lock first.
    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        previous = await load_rotation(
            ctx=rotation_ctx,
            rotation=RotationRef.by_id(rotation_oid),
            action="edit",
        )
        await ensure_rotation_leader_or_admin(ctx=rotation_ctx, rotation=previous, actor=actor, action="edit")
        try:
            updated = await update_rotation(
                rotation_id=rotation_oid,
                server_id=rotation_ctx.guild_id,
                curr_time=resolve_now(curr_time=rotation_ctx.curr_time),
                name=params.name,
                alias=params.alias,
                access=params.access,
                description=params.description,
            )
        except DuplicateRecordError as err:
            target_alias = previous.party.alias if isinstance(params.alias, UnsetType) else params.alias
            raise RotationError.already_exists(alias=target_alias) from err

        if updated is None:
            raise RotationError.not_found(rotation_id=str(rotation_oid))

    # Rename the Discord role outside the lock only when the alias changed.
    rename_warnings: tuple[PartyRoleWarningCode, ...] = ()
    if (
        rotation_ctx.guild is not None
        and updated.party.alias != previous.party.alias
        and updated.party.role_id is not None
    ):
        rename_warnings = await sync_party_role_rename(
            ctx=to_role_sync_ctx(ctx=rotation_ctx),
            party_id=rotation_oid,
            role_prefix=ROTATION_ROLE_NAME_PREFIX,
            mentionable=False,
        )

    return EditRotationResult(
        previous=previous,
        rotation=updated,
        role_warnings=merge_role_warnings(rename_warnings),
    )


async def update_rotation_channel(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
    channel: object,
) -> UpdateRotationChannelResult:
    """Verifies Server Admin access, validates the target channel/thread, and moves the rotation binding."""
    rotation_ctx = to_rotation_ctx(ctx=ctx)
    # Check admin permission and validate target channel permissions before acquiring the server lock.
    await authorize_server_admin(guild_id=rotation_ctx.guild_id, user=actor)
    target_channel_id = await validate_or_resolve_rotation_channel(ctx=rotation_ctx, channel=channel)

    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        previous = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="channel")
        previous_channel_id = previous.party.channel_id
        if previous_channel_id is None:
            raise RuntimeError(f"Rotation '{previous.party.alias}' is missing bound channel_id")
        # Return early without writing if the rotation is already bound to the target channel.
        if previous_channel_id == target_channel_id:
            return UpdateRotationChannelResult(
                rotation=previous,
                previous_channel_id=previous_channel_id,
                changed=False,
            )

        try:
            updated = await update_rotation(
                rotation_id=previous.id,
                server_id=rotation_ctx.guild_id,
                curr_time=resolve_now(curr_time=rotation_ctx.curr_time),
                channel_id=target_channel_id,
            )
        except PartyChannelAlreadyAssignedError as err:
            raise RotationError.channel_already_bound(
                channel_id=err.channel_id,
                conflict_alias=err.owner_alias,
                conflict_party_kind=err.owner_party_kind,
            ) from err

        if updated is None:
            raise_rotation_not_found(rotation=rotation, action="channel")

    return UpdateRotationChannelResult(
        rotation=updated,
        previous_channel_id=previous_channel_id,
        changed=(updated.party.channel_id != previous_channel_id),
    )


async def prepare_rotation_delete(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
) -> RotationDeleteContext:
    """Verifies Server Admin access and loads a rotation prior to delete confirmation."""
    rotation_ctx = to_rotation_ctx(ctx=ctx)
    await authorize_server_admin(guild_id=rotation_ctx.guild_id, user=actor)
    loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="delete")
    return RotationDeleteContext(rotation=loaded)


async def delete_server_rotation(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    rotation: RotationRef,
) -> DeleteRotationResult:
    """Verifies Server Admin access, deletes the rotation record, and deletes its Discord role."""
    rotation_ctx = to_rotation_ctx(ctx=ctx)
    await authorize_server_admin(guild_id=rotation_ctx.guild_id, user=actor)

    # Delete the database record inside the lock first, then delete the Discord role outside the lock.
    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        loaded = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="delete")
        deleted = await delete_rotation(
            rotation_id=loaded.id,
            server_id=rotation_ctx.guild_id,
        )
        if deleted is None:
            raise_rotation_not_found(rotation=rotation, action="delete")

    delete_warnings = await sync_party_role_delete(
        ctx=to_role_sync_ctx(ctx=rotation_ctx),
        party_id=deleted.id,
        role_id=deleted.party.role_id,
        alias=deleted.party.alias,
        reason=f"Deleted rotation '{deleted.party.alias}'",
    )

    increment_metric(
        server_id=rotation_ctx.guild_id,
        metric_key=MetricName.ROTATION_DELETED,
        user_type=resolve_metric_user_type(guild_id=rotation_ctx.guild_id, user=actor),
    )
    return DeleteRotationResult(
        rotation=deleted,
        role_warnings=merge_role_warnings(delete_warnings),
    )
