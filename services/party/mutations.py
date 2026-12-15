import logging

import discord

from data.common.errors import DuplicateRecordError, PartyChannelAlreadyAssignedError
from data.common.types import UNSET, UnsetType
from data.common.validators import ensure_utc_datetime
from data.metrics.constants import MetricName
from data.party.mutations import create_party, delete_party, update_party
from data.party.types import ExpiredPartyMembers
from data.server_config.queries import get_server_config
from services.common import resolve_now
from services.context import GuildContext, UserTarget, resolve_user_target_id
from services.metrics import resolve_metric_user_type
from services.party.common import (
    acquire_locked_party,
    ensure_leader_or_admin,
    load_party,
    to_party_ctx,
)
from services.party.errors import PartyError
from services.party.role_sync import (
    MemberRoleSyncSpec,
    merge_role_warnings,
    sync_party_role_delete,
    sync_party_role_for_users,
    sync_party_role_rename,
    unassign_expired_entries_reconciled,
)
from services.party.roles import create_party_role, delete_party_role
from services.party.scheduler import invalidate_party_member_expiration
from services.party.types import (
    CreatePartyInput,
    CreatePartyResult,
    DeletePartyResult,
    EditPartyInput,
    EditPartyResult,
    PartyChannelEditContext,
    PartyDeleteContext,
    PartyEditContext,
    PartyId,
    PartyRef,
    PartyRoleWarningCode,
    UpdatePartyChannelResult,
)
from services.party.validation import (
    validate_party_access,
    validate_party_alias,
    validate_party_bio,
    validate_party_category,
    validate_party_channel,
    validate_party_description,
    validate_party_name,
)
from utils.metrics import increment_metric

logger = logging.getLogger(__name__)


async def create_server_party(
    *,
    ctx: GuildContext,
    creator: UserTarget,
    data: CreatePartyInput,
) -> CreatePartyResult:
    """Validates inputs, creates a new server party, and provisions its Discord role when `ctx.guild` is provided."""
    party_ctx = to_party_ctx(ctx=ctx)
    creator_id = resolve_user_target_id(target=creator)
    validated_name = validate_party_name(name=data.name)
    validated_alias = validate_party_alias(alias=data.alias)
    validated_category = validate_party_category(category=data.category)
    validated_access = validate_party_access(access=data.access)
    validated_description = validate_party_description(description=data.description)
    validated_bio = validate_party_bio(bio=data.creator_bio)

    async with party_ctx.locks.acquire((party_ctx.guild_id, f"create:{validated_alias}")):
        try:
            party = await create_party(
                server_id=party_ctx.guild_id,
                name=validated_name,
                alias=validated_alias,
                category=validated_category,
                creator_id=creator_id,
                curr_time=resolve_now(curr_time=party_ctx.curr_time),
                access=validated_access,
                description=validated_description,
                creator_bio=validated_bio,
            )
        except DuplicateRecordError as err:
            raise PartyError.already_exists(alias=validated_alias) from err

    warnings: list[PartyRoleWarningCode] = []
    if party_ctx.guild is not None:
        divider_role_id: int | None = None
        try:
            config = await get_server_config(server_id=party_ctx.guild_id)
            divider_role_id = config.party_divider_role_id
        except Exception:
            logger.warning(
                "Failed to load server config divider role for server %s; creating party role at default position",
                party_ctx.guild_id,
                exc_info=True,
            )

        role_result = await create_party_role(
            guild=party_ctx.guild,
            alias=party.alias,
            divider_role_id=divider_role_id,
            reason=f"Created party '{party.alias}'",
        )
        warnings.extend(role_result.warnings)
        if role_result.role_id is not None and party.id is not None:
            role_save_expired: tuple[ExpiredPartyMembers, ...] = ()
            try:
                async with party_ctx.locks.acquire((party_ctx.guild_id, str(party.id))):
                    updated_res = await update_party(
                        party_id=party.id,
                        server_id=party_ctx.guild_id,
                        curr_time=party.updated_at,
                        role_id=role_result.role_id,
                    )
                    if updated_res is None:
                        updated = None
                    else:
                        updated = updated_res.party
                        role_save_expired = updated_res.expired_entries
            except Exception:
                await delete_party_role(
                    guild=party_ctx.guild,
                    role_id=role_result.role_id,
                    role=role_result.role,
                    reason=f"Rollback after failed role_id save for party '{party.alias}'",
                )
                raise
            if role_save_expired:
                warnings.extend(
                    await unassign_expired_entries_reconciled(ctx=party_ctx, expired_entries=role_save_expired)
                )
            if updated is None:
                await delete_party_role(
                    guild=party_ctx.guild,
                    role_id=role_result.role_id,
                    role=role_result.role,
                    reason=f"Cleanup role for deleted party '{party.alias}'",
                )
                raise PartyError.not_found(party_id=str(party.id))
            initial_alias = party.alias
            party = updated
            if party.alias != initial_alias:
                rename_warnings = await sync_party_role_rename(
                    ctx=party_ctx,
                    party_id=party.id,
                )
                warnings.extend(rename_warnings)
            assign_warnings = await sync_party_role_for_users(
                ctx=party_ctx,
                spec=MemberRoleSyncSpec(
                    party_id=party.id,
                    fallback_role_id=role_result.role_id,
                    user_ids=(creator_id,),
                    expected_member=True,
                    reason=f"Created party '{party.alias}'",
                    role=role_result.role,
                    members_by_id={creator_id: creator} if isinstance(creator, discord.Member) else None,
                ),
            )
            warnings.extend(assign_warnings)

    increment_metric(
        server_id=party_ctx.guild_id,
        metric_key=MetricName.PARTY_CREATED,
        user_type=resolve_metric_user_type(guild_id=party_ctx.guild_id, user=creator),
    )
    return CreatePartyResult(party=party, role_warnings=tuple(dict.fromkeys(warnings)))


async def prepare_party_edit(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    party: PartyRef,
) -> PartyEditContext:
    """Loads a party and verifies leader/admin permission prior to opening the Edit Party modal."""
    party_ctx = to_party_ctx(ctx=ctx)
    loaded = await load_party(ctx=party_ctx, party=party, action="edit")
    await ensure_leader_or_admin(ctx=party_ctx, party=loaded, actor=actor, action="edit")
    return PartyEditContext(party=loaded)


async def edit_server_party(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    party_id: PartyId | str,
    changes: EditPartyInput,
) -> EditPartyResult:
    """Validates updated metadata, enforces leader/admin access, updates the party, and renames its role if needed."""
    validated_name = UNSET if isinstance(changes.name, UnsetType) else validate_party_name(name=changes.name)
    validated_alias = UNSET if isinstance(changes.alias, UnsetType) else validate_party_alias(alias=changes.alias)
    validated_category = (
        UNSET if isinstance(changes.category, UnsetType) else validate_party_category(category=changes.category)
    )
    validated_access = UNSET if isinstance(changes.access, UnsetType) else validate_party_access(access=changes.access)
    validated_description = (
        UNSET
        if isinstance(changes.description, UnsetType)
        else validate_party_description(description=changes.description)
    )

    party_ctx = to_party_ctx(ctx=ctx)
    expired_warnings: list[PartyRoleWarningCode] = []
    tx_expired_entries: tuple[ExpiredPartyMembers, ...] = ()
    async with acquire_locked_party(
        ctx=party_ctx,
        party=PartyRef.by_id(party_id),
        expired_warnings_out=expired_warnings,
        action="edit",
    ) as (party_oid, _, previous, locked_now):
        await ensure_leader_or_admin(ctx=party_ctx, party=previous, actor=actor, action="edit")
        try:
            updated_res = await update_party(
                party_id=party_oid,
                server_id=party_ctx.guild_id,
                curr_time=locked_now,
                name=validated_name,
                alias=validated_alias,
                category=validated_category,
                access=validated_access,
                description=validated_description,
            )
        except DuplicateRecordError as err:
            target_alias = previous.alias if isinstance(validated_alias, UnsetType) else validated_alias
            raise PartyError.already_exists(alias=target_alias) from err

        if updated_res is None:
            raise PartyError.not_found(party_id=str(party_oid))
        updated = updated_res.party
        tx_expired_entries = updated_res.expired_entries

    tx_expired_warnings = (
        await unassign_expired_entries_reconciled(ctx=party_ctx, expired_entries=tx_expired_entries)
        if tx_expired_entries
        else ()
    )

    rename_warnings: tuple[PartyRoleWarningCode, ...] = ()
    if party_ctx.guild is not None and updated.alias != previous.alias and updated.role_id is not None:
        rename_warnings = await sync_party_role_rename(
            ctx=party_ctx,
            party_id=party_oid,
        )

    return EditPartyResult(
        previous=previous,
        party=updated,
        role_warnings=merge_role_warnings(expired_warnings, tx_expired_warnings, rename_warnings),
    )


async def prepare_party_delete(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    party: PartyRef,
) -> PartyDeleteContext:
    """Loads a party and verifies leader/admin permission prior to delete confirmation."""
    party_ctx = to_party_ctx(ctx=ctx)
    loaded = await load_party(ctx=party_ctx, party=party, action="delete")
    await ensure_leader_or_admin(ctx=party_ctx, party=loaded, actor=actor, action="delete")
    return PartyDeleteContext(party=loaded)


async def prepare_party_channel_edit(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    party: PartyRef,
) -> PartyChannelEditContext:
    """Loads a party and checks leader/admin permission before opening the channel editor."""
    party_ctx = to_party_ctx(ctx=ctx)
    loaded = await load_party(ctx=party_ctx, party=party, action="channel")
    await ensure_leader_or_admin(ctx=party_ctx, party=loaded, actor=actor, action="channel")
    return PartyChannelEditContext(party=loaded)


async def update_party_channel(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    party: PartyRef,
    channel: object | None,
) -> UpdatePartyChannelResult:
    """Validates a selected channel/thread, verifies leader/admin access, and saves or clears `channel_id`."""
    target_channel_id = validate_party_channel(channel=channel, guild_id=ctx.guild_id)
    party_ctx = to_party_ctx(ctx=ctx)
    expired_warnings: list[PartyRoleWarningCode] = []
    tx_expired_entries: tuple[ExpiredPartyMembers, ...] = ()
    changed = False

    async with acquire_locked_party(
        ctx=party_ctx,
        party=party,
        expired_warnings_out=expired_warnings,
        action="channel",
    ) as (party_oid, expected_alias, previous, locked_now):
        # Re-check inside the lock in case the caller lost leader/admin access while the editor was open.
        await ensure_leader_or_admin(ctx=party_ctx, party=previous, actor=actor, action="channel")
        if previous.channel_id == target_channel_id:
            updated = previous
        else:
            try:
                updated_res = await update_party(
                    party_id=party_oid,
                    server_id=party_ctx.guild_id,
                    curr_time=locked_now,
                    channel_id=target_channel_id,
                )
            except PartyChannelAlreadyAssignedError as err:
                conflict_channel_id = target_channel_id if target_channel_id is not None else err.channel_id
                raise PartyError.channel_already_attached(
                    channel_id=conflict_channel_id,
                    conflict_alias=err.owner_alias,
                ) from err

            if updated_res is None:
                raise PartyError.not_found(alias=expected_alias, party_id=str(party_oid))
            updated = updated_res.party
            tx_expired_entries = updated_res.expired_entries
            changed = updated.channel_id != previous.channel_id

    # Reconcile any expired-member Discord role removals outside the party lock.
    tx_expired_warnings = (
        await unassign_expired_entries_reconciled(ctx=party_ctx, expired_entries=tx_expired_entries)
        if tx_expired_entries
        else ()
    )

    return UpdatePartyChannelResult(
        party=updated,
        previous_channel_id=previous.channel_id,
        changed=changed,
        role_warnings=merge_role_warnings(expired_warnings, tx_expired_warnings),
    )


async def delete_server_party(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    party: PartyRef,
) -> DeletePartyResult:
    """Verifies leader/admin access, deletes a party record, and deletes its Discord role."""
    party_ctx = to_party_ctx(ctx=ctx)
    expired_warnings: list[PartyRoleWarningCode] = []
    async with acquire_locked_party(
        ctx=party_ctx,
        party=party,
        expired_warnings_out=expired_warnings,
        action="delete",
    ) as (party_oid, expected_alias, loaded, _):
        await ensure_leader_or_admin(ctx=party_ctx, party=loaded, actor=actor, action="delete")
        deleted = await delete_party(party_id=party_oid, server_id=party_ctx.guild_id)
        if deleted is None:
            raise PartyError.not_found(alias=expected_alias, party_id=str(party_oid))

    earliest_deleted_expiry = min(
        (ensure_utc_datetime(m.expires_at) for m in deleted.members if m.expires_at is not None),
        default=None,
    )
    if earliest_deleted_expiry is not None:
        invalidate_party_member_expiration(cleared_expires_at=earliest_deleted_expiry)

    delete_warnings = await sync_party_role_delete(
        ctx=party_ctx,
        party_id=party_oid,
        role_id=deleted.role_id,
        alias=deleted.alias,
    )

    increment_metric(
        server_id=party_ctx.guild_id,
        metric_key=MetricName.PARTY_DELETED,
        user_type=resolve_metric_user_type(guild_id=party_ctx.guild_id, user=actor),
    )
    return DeletePartyResult(
        party=deleted,
        role_warnings=merge_role_warnings(expired_warnings, delete_warnings),
    )
