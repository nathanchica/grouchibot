from collections.abc import Mapping
from typing import Final, NoReturn

import discord

from data.common.errors import DuplicateRecordError, PartyChannelAlreadyAssignedError
from data.common.types import UNSET, UnsetType
from data.metrics.constants import MetricName
from data.party.constants import PartyMembershipType
from data.rotation.constants import DEFAULT_ROTATION_PAGE_SIZE, RotationStatus
from data.rotation.models import Rotation
from data.rotation.mutations import create_rotation, delete_rotation, update_rotation
from data.rotation.queries import get_rotation, get_rotation_summary, get_rotations
from data.rotation.types import RotationListEntry, RotationSummary, RotationTeamSummary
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
    validate_rotation_access,
    validate_rotation_alias,
    validate_rotation_description,
    validate_rotation_name,
)
from utils.metrics import increment_metric
from utils.user import resolve_display_names

MAX_ROTATION_AUTOCOMPLETE_RESULTS: Final[int] = 25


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
    if actor.id in rotation.party.leader_ids:
        return
    if await is_actor_server_admin(ctx=ctx, actor=actor):
        return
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
    permanent_member_ids = [
        member.user_id for member in rotation.party.members if member.membership_type == PartyMembershipType.PERMANENT
    ]
    team_summaries = tuple(
        RotationTeamSummary(
            team_id=team.id,
            name=team.name,
            sort_order=team.sort_order,
            slot_count=len(team.slots),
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
    )
    if summary is None:
        raise_rotation_not_found(
            rotation=rotation,
            normalized_alias=validated_alias,
            action="view",
        )

    resolved_guild = ctx.guild if ctx.guild is not None else (ctx.bot.get_guild(ctx.guild_id) if ctx.bot else None)
    display_names = await resolve_display_names(
        guild=resolved_guild,
        bot=ctx.bot,
        user_ids=summary.leader_ids,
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
    if scope == "admin" and not await is_actor_server_admin(ctx=ctx, actor=user):
        return []

    list_page = await get_rotations(
        server_id=ctx.guild_id,
        page=0,
        page_size=limit,
        alias_prefix=prefix,
        status=status,
    )
    return list(list_page.entries)


async def create_server_rotation(
    *,
    ctx: GuildContext,
    creator: discord.User | discord.Member,
    channel: object,
    data: CreateRotationInput,
) -> CreateRotationResult:
    """Validates admin permissions, channel binding, and metadata, then creates a rotation and its Discord role."""
    rotation_ctx = to_rotation_ctx(ctx=ctx)
    config = await authorize_server_admin(guild_id=rotation_ctx.guild_id, user=creator)

    validated_name = validate_rotation_name(name=data.name)
    validated_alias = validate_rotation_alias(alias=data.alias)
    validated_access = validate_rotation_access(access=data.access)
    validated_description = validate_rotation_description(description=data.description)
    target_channel_id = await validate_or_resolve_rotation_channel(ctx=rotation_ctx, channel=channel)

    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        try:
            rotation = await create_rotation(
                server_id=rotation_ctx.guild_id,
                name=validated_name,
                alias=validated_alias,
                creator_id=creator.id,
                channel_id=target_channel_id,
                curr_time=resolve_now(curr_time=rotation_ctx.curr_time),
                access=validated_access,
                description=validated_description,
            )
        except PartyChannelAlreadyAssignedError as err:
            raise RotationError.channel_already_bound(
                channel_id=err.channel_id,
                conflict_alias=err.owner_alias,
                conflict_party_kind=err.owner_party_kind,
            ) from err
        except DuplicateRecordError as err:
            raise RotationError.already_exists(alias=validated_alias) from err

    warnings: list[PartyRoleWarningCode] = []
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
                async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
                    updated = await update_rotation(
                        rotation_id=rotation.id,
                        server_id=rotation_ctx.guild_id,
                        curr_time=rotation.updated_at,
                        role_id=role_result.role_id,
                    )
            except Exception:
                await delete_party_role(
                    guild=rotation_ctx.guild,
                    role_id=role_result.role_id,
                    role=role_result.role,
                    reason=f"Rollback after failed role_id save for rotation '{rotation.party.alias}'",
                )
                raise

            if updated is None:
                await delete_party_role(
                    guild=rotation_ctx.guild,
                    role_id=role_result.role_id,
                    role=role_result.role,
                    reason=f"Cleanup role for deleted rotation '{rotation.party.alias}'",
                )
                raise RotationError.not_found(rotation_id=str(rotation.id))

            initial_alias = rotation.party.alias
            rotation = updated
            if rotation.party.alias != initial_alias:
                rename_warnings = await sync_party_role_rename(
                    ctx=to_role_sync_ctx(ctx=rotation_ctx),
                    party_id=rotation.id,
                    role_prefix=ROTATION_ROLE_NAME_PREFIX,
                    mentionable=False,
                )
                warnings.extend(rename_warnings)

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
    changes: EditRotationInput,
) -> EditRotationResult:
    """Validates metadata edits, enforces leader/admin access, updates the rotation, and renames its role."""
    validated_name = UNSET if isinstance(changes.name, UnsetType) else validate_rotation_name(name=changes.name)
    validated_alias = UNSET if isinstance(changes.alias, UnsetType) else validate_rotation_alias(alias=changes.alias)
    validated_access = (
        UNSET if isinstance(changes.access, UnsetType) else validate_rotation_access(access=changes.access)
    )
    validated_description = (
        UNSET
        if isinstance(changes.description, UnsetType)
        else validate_rotation_description(description=changes.description)
    )

    rotation_ctx = to_rotation_ctx(ctx=ctx)
    rotation_oid = normalize_rotation_id(rotation_id)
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
                name=validated_name,
                alias=validated_alias,
                access=validated_access,
                description=validated_description,
            )
        except DuplicateRecordError as err:
            target_alias = previous.party.alias if isinstance(validated_alias, UnsetType) else validated_alias
            raise RotationError.already_exists(alias=target_alias) from err

        if updated is None:
            raise RotationError.not_found(rotation_id=str(rotation_oid))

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
    await authorize_server_admin(guild_id=rotation_ctx.guild_id, user=actor)
    target_channel_id = await validate_or_resolve_rotation_channel(ctx=rotation_ctx, channel=channel)

    async with rotation_ctx.locks.acquire(rotation_ctx.guild_id):
        previous = await load_rotation(ctx=rotation_ctx, rotation=rotation, action="channel")
        previous_channel_id = previous.party.channel_id
        if previous_channel_id is None:
            raise RuntimeError(f"Rotation '{previous.party.alias}' is missing bound channel_id")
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
