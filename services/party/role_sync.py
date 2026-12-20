import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final
from uuid import UUID

import discord

from data.party.constants import PartyKind
from data.party.queries import get_party_role_snapshot
from data.party.types import ExpiredPartyMembers
from services.common import resolve_now
from services.party.roles import (
    PARTY_ROLE_SYNC_CONCURRENCY,
    assign_party_role_to_members,
    delete_party_role,
    rename_party_role,
    role_prefix_for_party_kind,
    unassign_expired_party_roles,
    unassign_party_role_from_members,
)
from services.party.types import PartyActionContext, PartyRoleWarningCode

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

    party_id: UUID
    fallback_role_id: int | None
    user_ids: Sequence[int]
    expected_member: bool
    reason: str
    role: discord.Role | None = None
    members_by_id: Mapping[int, discord.Member] | None = None
    is_expired_cleanup: bool = False


async def sync_party_role_rename(
    *,
    ctx: PartyActionContext,
    party_id: UUID,
    role_prefix: str | None = None,
    mentionable: bool | None = None,
    reason: str | None = None,
) -> tuple[PartyRoleWarningCode, ...]:
    """Reconciles a party's or rotation's Discord role name and mentionable state under the role-meta lock."""
    if ctx.guild is None:
        return ()
    async with ctx.locks.acquire((ctx.guild_id, f"role-meta:{party_id}")):
        snapshot = await get_party_role_snapshot(
            party_id=party_id,
            server_id=ctx.guild_id,
            curr_time=resolve_now(curr_time=ctx.curr_time),
        )
        if snapshot is None or snapshot.role_id is None:
            return ()
        resolved_prefix = (
            role_prefix if role_prefix is not None else role_prefix_for_party_kind(party_kind=snapshot.party_kind)
        )
        resolved_mentionable = (
            mentionable if mentionable is not None else (False if snapshot.party_kind is PartyKind.ROTATION else None)
        )
        if reason is not None:
            resolved_reason = reason
        elif snapshot.party_kind is PartyKind.ROTATION:
            resolved_reason = f"Rotation alias updated to '{snapshot.alias}'"
        else:
            resolved_reason = None
        return await rename_party_role(
            guild=ctx.guild,
            role_id=snapshot.role_id,
            new_alias=snapshot.alias,
            role_prefix=resolved_prefix,
            mentionable=resolved_mentionable,
            reason=resolved_reason,
        )


async def sync_party_role_delete(
    *,
    ctx: PartyActionContext,
    party_id: UUID,
    role_id: int | None,
    alias: str,
    reason: str | None = None,
) -> tuple[PartyRoleWarningCode, ...]:
    """Deletes a party's Discord role under the role-meta lock."""
    if ctx.guild is None or role_id is None:
        return ()
    async with ctx.locks.acquire((ctx.guild_id, f"role-meta:{party_id}")):
        return await delete_party_role(
            guild=ctx.guild,
            role_id=role_id,
            reason=reason or f"Deleted party '{alias}'",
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

    async def _process_one(user_id: int) -> None:
        nonlocal aborted_warning
        if aborted_warning is not None:
            return
        async with semaphore:
            if aborted_warning is not None:
                return
            async with ctx.locks.acquire((ctx.guild_id, f"role-member:{spec.party_id}:{user_id}")):
                if aborted_warning is not None:
                    return
                snapshot = await get_party_role_snapshot(
                    party_id=spec.party_id,
                    server_id=ctx.guild_id,
                    curr_time=resolve_now(curr_time=ctx.curr_time),
                    user_ids=(user_id,),
                )
                if snapshot is None:
                    return
                target_role_id = snapshot.role_id or spec.fallback_role_id
                if target_role_id is None:
                    return
                is_active = user_id in snapshot.active_member_ids
                if spec.expected_member:
                    if not is_active:
                        return
                    resolved_role = spec.role if spec.role is not None and spec.role.id == target_role_id else None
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
                                    server_id=ctx.guild_id,
                                    party_id=spec.party_id,
                                    alias=snapshot.alias,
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
