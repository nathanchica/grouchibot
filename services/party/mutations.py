import logging

import discord
from bson import ObjectId

from data.common.errors import DuplicateRecordError as PgDuplicateRecordError
from data.common.types import UNSET as PG_UNSET
from data.config.queries import get_server_config as pg_get_server_config
from data.party.mutations import (
    create_party as pg_create_party,
)
from data.party.mutations import (
    delete_party as pg_delete_party,
)
from data.party.mutations import (
    update_party as pg_update_party,
)
from db.errors import DuplicateRecordError
from db.parties.common import resolve_now
from db.parties.mutations import create_party, delete_party, update_party
from db.parties.types import UNSET, ExpiredPartyMembers, PartyId, UnsetType
from db.server_config import get_server_config
from db.validators import validate_party_access, validate_party_category
from services.context import GuildContext, UserTarget, resolve_user_target_id
from services.data_adapters import (
    to_expired_party_members_tuple,
    to_party,
    to_pg_unset,
    to_server_config,
)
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
from services.party.types import (
    CreatePartyInput,
    CreatePartyResult,
    DeletePartyResult,
    EditPartyInput,
    EditPartyResult,
    PartyDeleteContext,
    PartyEditContext,
    PartyRef,
    PartyRoleWarningCode,
)
from services.party.validation import (
    validate_party_alias,
    validate_party_bio,
    validate_party_description,
    validate_party_name,
)
from utils.experimentation import FeatureFlag, is_feature_enabled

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
    creator_id_str = str(creator_id)
    validated_name = validate_party_name(name=data.name)
    validated_alias = validate_party_alias(alias=data.alias)
    validated_category = validate_party_category(data.category)
    validated_access = validate_party_access(data.access)
    validated_description = validate_party_description(description=data.description)
    validated_bio = validate_party_bio(bio=data.creator_bio)

    use_postgres = is_feature_enabled(FeatureFlag.USE_POSTGRES)
    async with party_ctx.locks.acquire((party_ctx.server_id, f"create:{validated_alias}")):
        try:
            if use_postgres:
                pg_party = await pg_create_party(
                    server_id=party_ctx.server_id,
                    name=validated_name,
                    alias=validated_alias,
                    category=validated_category.value,
                    creator_id=creator_id_str,
                    curr_time=resolve_now(now=party_ctx.now),
                    access=validated_access.value,
                    description=validated_description,
                    creator_bio=validated_bio,
                )
                party = to_party(party=pg_party)
            else:
                party = await create_party(
                    db=party_ctx.db,
                    server_id=party_ctx.server_id,
                    name=validated_name,
                    alias=validated_alias,
                    category=validated_category,
                    creator_id=creator_id_str,
                    access=validated_access,
                    description=validated_description,
                    creator_bio=validated_bio,
                    now=party_ctx.now,
                )
        except (DuplicateRecordError, PgDuplicateRecordError) as err:
            raise PartyError.already_exists(alias=validated_alias) from err

    warnings: list[PartyRoleWarningCode] = []
    if party_ctx.guild is not None:
        divider_role_id: str | None = None
        try:
            if use_postgres:
                config = to_server_config(config=await pg_get_server_config(server_id=party_ctx.server_id))
            else:
                config = await get_server_config(db=party_ctx.db, server_id=party_ctx.server_id)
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
                async with party_ctx.locks.acquire((party_ctx.server_id, str(party.id))):
                    if use_postgres:
                        pg_updated = await pg_update_party(
                            party_id=party.id,
                            server_id=party_ctx.server_id,
                            curr_time=party.updated_at,
                            role_id=role_result.role_id,
                        )
                        if pg_updated is None:
                            updated = None
                        else:
                            updated = to_party(party=pg_updated.party)
                            role_save_expired = to_expired_party_members_tuple(entries=pg_updated.expired_entries)
                    else:
                        updated = await update_party(
                            db=party_ctx.db,
                            party_id=party.id,
                            server_id=party_ctx.server_id,
                            role_id=role_result.role_id,
                            now=party.updated_at,
                        )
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
            else:
                initial_alias = party.alias
                party = updated
                resolved_party_id = party.id or ObjectId()
                if party.alias != initial_alias:
                    rename_warnings = await sync_party_role_rename(
                        ctx=party_ctx,
                        party_id=resolved_party_id,
                    )
                    warnings.extend(rename_warnings)
                assign_warnings = await sync_party_role_for_users(
                    ctx=party_ctx,
                    spec=MemberRoleSyncSpec(
                        party_id=resolved_party_id,
                        fallback_role_id=role_result.role_id,
                        user_ids=(creator_id_str,),
                        expected_member=True,
                        reason=f"Created party '{party.alias}'",
                        role=role_result.role,
                        members_by_id={creator_id_str: creator} if isinstance(creator, discord.Member) else None,
                    ),
                )
                warnings.extend(assign_warnings)

    return CreatePartyResult(party=party, role_warnings=tuple(dict.fromkeys(warnings)))


async def prepare_party_edit(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    party: PartyRef,
) -> PartyEditContext:
    """Loads a party and verifies leader/admin permission prior to opening the Edit Party modal."""
    party_ctx = to_party_ctx(ctx=ctx)
    loaded = await load_party(ctx=party_ctx, party=party)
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
    validated_category = UNSET if isinstance(changes.category, UnsetType) else validate_party_category(changes.category)
    validated_access = UNSET if isinstance(changes.access, UnsetType) else validate_party_access(changes.access)
    validated_description = (
        UNSET
        if isinstance(changes.description, UnsetType)
        else validate_party_description(description=changes.description)
    )

    use_postgres = is_feature_enabled(FeatureFlag.USE_POSTGRES)
    party_ctx = to_party_ctx(ctx=ctx)
    expired_warnings: list[PartyRoleWarningCode] = []
    tx_expired_entries: tuple[ExpiredPartyMembers, ...] = ()
    async with acquire_locked_party(
        ctx=party_ctx,
        party=PartyRef.by_id(party_id),
        expired_warnings_out=expired_warnings,
    ) as (party_oid, _, previous, locked_now):
        await ensure_leader_or_admin(ctx=party_ctx, party=previous, actor=actor, action="edit")
        try:
            if use_postgres:
                pg_updated = await pg_update_party(
                    party_id=party_oid,
                    server_id=party_ctx.server_id,
                    curr_time=locked_now,
                    name=to_pg_unset(validated_name),
                    alias=to_pg_unset(validated_alias),
                    category=PG_UNSET if isinstance(validated_category, UnsetType) else validated_category.value,
                    access=PG_UNSET if isinstance(validated_access, UnsetType) else validated_access.value,
                    description=to_pg_unset(validated_description),
                )
                if pg_updated is None:
                    updated = None
                else:
                    updated = to_party(party=pg_updated.party)
                    tx_expired_entries = to_expired_party_members_tuple(entries=pg_updated.expired_entries)
            else:
                updated = await update_party(
                    db=party_ctx.db,
                    party_id=party_oid,
                    server_id=party_ctx.server_id,
                    name=validated_name,
                    alias=validated_alias,
                    category=validated_category,
                    access=validated_access,
                    description=validated_description,
                    now=locked_now,
                )
        except (DuplicateRecordError, PgDuplicateRecordError) as err:
            target_alias = previous.alias if isinstance(validated_alias, UnsetType) else validated_alias
            raise PartyError.already_exists(alias=target_alias) from err

        if updated is None:
            raise PartyError.not_found(party_id=str(party_oid))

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
    loaded = await load_party(ctx=party_ctx, party=party)
    await ensure_leader_or_admin(ctx=party_ctx, party=loaded, actor=actor, action="delete")
    return PartyDeleteContext(party=loaded)


async def delete_server_party(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    party: PartyRef,
) -> DeletePartyResult:
    """Verifies leader/admin access, deletes a party document, and deletes its Discord role."""
    party_ctx = to_party_ctx(ctx=ctx)
    expired_warnings: list[PartyRoleWarningCode] = []
    async with acquire_locked_party(
        ctx=party_ctx,
        party=party,
        expired_warnings_out=expired_warnings,
    ) as (party_oid, expected_alias, loaded, _):
        await ensure_leader_or_admin(ctx=party_ctx, party=loaded, actor=actor, action="delete")
        if is_feature_enabled(FeatureFlag.USE_POSTGRES):
            pg_deleted = await pg_delete_party(party_id=party_oid, server_id=party_ctx.server_id)
            deleted = None if pg_deleted is None else to_party(party=pg_deleted)
        else:
            deleted = await delete_party(db=party_ctx.db, party_id=party_oid, server_id=party_ctx.server_id)
        if deleted is None:
            raise PartyError.not_found(alias=expected_alias, party_id=str(party_oid))

    delete_warnings = await sync_party_role_delete(
        ctx=party_ctx,
        party_id=party_oid,
        role_id=deleted.role_id,
        alias=deleted.alias,
    )

    return DeletePartyResult(
        party=deleted,
        role_warnings=merge_role_warnings(expired_warnings, delete_warnings),
    )
