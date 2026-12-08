import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

import discord

from data.party.queries import get_party_role_snapshot as pg_get_party_role_snapshot
from db.parties.common import resolve_now
from db.parties.queries import get_party_role_sync_state
from db.parties.types import ExpiredPartyMembers, PartyId
from services.data_adapters import to_party_role_sync_state
from services.party.roles import (
    PARTY_ROLE_SYNC_CONCURRENCY,
    assign_party_role_to_members,
    delete_party_role,
    rename_party_role,
    unassign_expired_party_roles,
    unassign_party_role_from_members,
)
from services.party.types import PartyActionContext, PartyRoleWarningCode
from utils.experimentation import FeatureFlag, is_feature_enabled

logger = logging.getLogger(__name__)

_ABORT_MEMBER_ROLE_SYNC_WARNINGS: Final[frozenset[PartyRoleWarningCode]] = frozenset(
    {
        "role_missing",
        "role_assign_missing_permissions",
        "role_unassign_missing_permissions",
        "expired_role_unassign_missing_permissions",
    }
)


def merge_role_warnings(*warning_groups: Sequence[PartyRoleWarningCode]) -> tuple[PartyRoleWarningCode, ...]:
    """Merges sequences of role warning codes while preserving order and removing duplicates."""
    merged: list[PartyRoleWarningCode] = []
    for group in warning_groups:
        merged.extend(group)
    return tuple(dict.fromkeys(merged))


@dataclass(frozen=True, slots=True)
class MemberRoleSyncSpec:
    """Parameters describing a reconciled per-member party role sync operation."""

    party_id: PartyId
    fallback_role_id: str | None
    user_ids: Sequence[str]
    expected_member: bool
    reason: str
    role: discord.Role | None = None
    members_by_id: Mapping[str, discord.Member] | None = None
    is_expired_cleanup: bool = False


async def sync_party_role_rename(
    *,
    ctx: PartyActionContext,
    party_id: PartyId,
) -> tuple[PartyRoleWarningCode, ...]:
    """Reconciles a party's Discord role name with its current DB alias under the role-meta lock."""
    if ctx.guild is None:
        return ()
    async with ctx.locks.acquire((ctx.server_id, f"role-meta:{party_id}")):
        if is_feature_enabled(FeatureFlag.USE_POSTGRES):
            snapshot = await pg_get_party_role_snapshot(
                party_id=party_id,
                server_id=ctx.server_id,
                curr_time=resolve_now(now=ctx.now),
            )
            state = None if snapshot is None else to_party_role_sync_state(snapshot=snapshot)
        else:
            state = await get_party_role_sync_state(db=ctx.db, party_id=party_id, server_id=ctx.server_id)
        if state is None or state.role_id is None:
            return ()
        return await rename_party_role(
            guild=ctx.guild,
            role_id=state.role_id,
            new_alias=state.alias,
        )


async def sync_party_role_delete(
    *,
    ctx: PartyActionContext,
    party_id: PartyId,
    role_id: str | None,
    alias: str,
) -> tuple[PartyRoleWarningCode, ...]:
    """Deletes a party's Discord role under the role-meta lock."""
    if ctx.guild is None or role_id is None:
        return ()
    async with ctx.locks.acquire((ctx.server_id, f"role-meta:{party_id}")):
        return await delete_party_role(
            guild=ctx.guild,
            role_id=role_id,
            reason=f"Deleted party '{alias}'",
        )


async def sync_party_role_for_users(
    *,
    ctx: PartyActionContext,
    spec: MemberRoleSyncSpec,
) -> tuple[PartyRoleWarningCode, ...]:
    """Assigns or unassigns a party role per user after re-reading authoritative DB membership state."""
    guild = ctx.guild
    if guild is None:
        return ()
    deduped_ids = tuple(dict.fromkeys(spec.user_ids))
    if not deduped_ids:
        return ()

    semaphore = asyncio.Semaphore(PARTY_ROLE_SYNC_CONCURRENCY)
    aborted_warning: PartyRoleWarningCode | None = None
    warnings: list[PartyRoleWarningCode] = []

    async def _process_one(user_id: str) -> None:
        nonlocal aborted_warning
        if aborted_warning is not None:
            return
        async with semaphore:
            if aborted_warning is not None:
                return
            async with ctx.locks.acquire((ctx.server_id, f"role-member:{spec.party_id}:{user_id}")):
                if aborted_warning is not None:
                    return
                if is_feature_enabled(FeatureFlag.USE_POSTGRES):
                    snapshot = await pg_get_party_role_snapshot(
                        party_id=spec.party_id,
                        server_id=ctx.server_id,
                        curr_time=resolve_now(now=ctx.now),
                        user_ids=(user_id,),
                    )
                    state = None if snapshot is None else to_party_role_sync_state(snapshot=snapshot)
                else:
                    state = await get_party_role_sync_state(
                        db=ctx.db,
                        party_id=spec.party_id,
                        server_id=ctx.server_id,
                        user_ids=(user_id,),
                        now=ctx.now,
                    )
                if state is None:
                    return
                target_role_id = state.role_id or spec.fallback_role_id
                if target_role_id is None:
                    return
                is_active = user_id in state.active_member_ids
                if spec.expected_member:
                    if not is_active:
                        return
                    resolved_role = spec.role if spec.role is not None and str(spec.role.id) == target_role_id else None
                    step_warnings = await assign_party_role_to_members(
                        guild=guild,
                        role_id=target_role_id,
                        role=resolved_role,
                        user_ids=(user_id,),
                        members_by_id=spec.members_by_id,
                        reason=spec.reason,
                        force=True,
                    )
                else:
                    if is_active:
                        return
                    if spec.is_expired_cleanup:
                        step_warnings = await unassign_expired_party_roles(
                            guild=guild,
                            expired_entries=(
                                ExpiredPartyMembers(
                                    server_id=ctx.server_id,
                                    party_id=spec.party_id,
                                    alias=state.alias,
                                    role_id=target_role_id,
                                    user_ids=(user_id,),
                                ),
                            ),
                            force=True,
                        )
                    else:
                        step_warnings = await unassign_party_role_from_members(
                            guild=guild,
                            role_id=target_role_id,
                            user_ids=(user_id,),
                            members_by_id=spec.members_by_id,
                            reason=spec.reason,
                            force=True,
                        )
                if step_warnings:
                    for code in step_warnings:
                        if code in _ABORT_MEMBER_ROLE_SYNC_WARNINGS:
                            aborted_warning = code
                    warnings.extend(step_warnings)

    await asyncio.gather(*(_process_one(user_id) for user_id in deduped_ids))
    return tuple(dict.fromkeys(warnings))


async def unassign_expired_entries_reconciled(
    *,
    ctx: PartyActionContext,
    expired_entries: Sequence[ExpiredPartyMembers],
) -> tuple[PartyRoleWarningCode, ...]:
    """Reconciles and unassigns Discord party roles for pruned expired temporary members."""
    if ctx.guild is None or not expired_entries:
        return ()
    warnings: list[PartyRoleWarningCode] = []
    for entry in expired_entries:
        if entry.role_id is None or not entry.user_ids:
            continue
        try:
            if entry.party_id is None:
                entry_warnings = await unassign_expired_party_roles(
                    guild=ctx.guild,
                    expired_entries=(entry,),
                    force=True,
                )
            else:
                entry_warnings = await sync_party_role_for_users(
                    ctx=ctx,
                    spec=MemberRoleSyncSpec(
                        party_id=entry.party_id,
                        fallback_role_id=entry.role_id,
                        user_ids=entry.user_ids,
                        expected_member=False,
                        reason=f"Temporary membership expired in party '{entry.alias}'",
                        is_expired_cleanup=True,
                    ),
                )
            warnings.extend(entry_warnings)
        except Exception:
            logger.warning(
                "Unexpected error reconciling expired party role %s in server %s",
                entry.role_id,
                entry.server_id,
                exc_info=True,
            )
            warnings.append("expired_role_unassign_failed")
    return tuple(dict.fromkeys(warnings))
