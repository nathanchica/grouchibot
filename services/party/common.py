import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import NoReturn, assert_never
from uuid import UUID

import discord

from data.party.constants import PartyKind
from data.party.models import Party
from data.party.mutations import delete_expired_party_members
from data.party.queries import get_party
from data.party.types import ExpiredPartyMembers, PartySummary
from services.common import authorize_server_admin, resolve_now
from services.context import GuildContext
from services.errors import AdminPermissionError
from services.party.errors import PartyError
from services.party.role_sync import unassign_expired_entries_reconciled
from services.party.types import (
    DEFAULT_PARTY_LOCKS,
    PartyActionContext,
    PartyByAlias,
    PartyById,
    PartyRef,
    PartyRoleWarningCode,
)
from services.party.validation import validate_party_alias
from utils.user import is_bot_or_system_user

logger = logging.getLogger(__name__)


def ensure_standard_party(
    *,
    party: Party | PartySummary,
    action: str | None = None,
) -> None:
    """Rejects rotation rows when a `/party` command expects a standard party."""
    if party.party_kind != PartyKind.STANDARD:
        raise PartyError.rotation_party(
            alias=party.alias,
            action=action,
            channel_id=party.channel_id,
        )


def normalize_party_lookup_args(*, party: PartyRef) -> tuple[UUID | None, str | None]:
    """Extracts and validates `(party_id, normalized_alias)` from a `PartyRef`."""
    match party:
        case PartyById(party_id=party_id):
            return party_id, None
        case PartyByAlias(alias=alias):
            return None, validate_party_alias(alias=alias)
        case _:
            assert_never(party)


def raise_party_read_not_found(
    *,
    ctx: PartyActionContext,
    party_oid: UUID | None,
    alias: str | None,
    role_warnings: Sequence[PartyRoleWarningCode],
) -> NoReturn:
    """Logs any expired-role warnings from a read probe and raises `PartyError.not_found`."""
    if role_warnings:
        logger.warning(
            "Failed to unassign expired party role for missing/renamed party %r in server %s: %s",
            alias or str(party_oid),
            ctx.guild_id,
            ", ".join(role_warnings),
        )
    resolved_party_id = None if alias is not None else str(party_oid)
    raise PartyError.not_found(alias=alias, party_id=resolved_party_id)


def to_party_ctx(*, ctx: GuildContext) -> PartyActionContext:
    """Returns `ctx` when it is already a `PartyActionContext`, or attaches default party locks."""
    if isinstance(ctx, PartyActionContext):
        return ctx
    return PartyActionContext(
        guild_id=ctx.guild_id,
        guild=ctx.guild,
        bot=ctx.bot,
        curr_time=ctx.curr_time,
        locks=DEFAULT_PARTY_LOCKS,
    )


async def is_actor_server_admin(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
) -> bool:
    """Returns True if `actor` has server admin privileges in `ctx.guild_id`."""
    try:
        await authorize_server_admin(guild_id=ctx.guild_id, user=actor)
        return True
    except AdminPermissionError:
        return False


async def ensure_leader_or_admin(
    *,
    ctx: GuildContext,
    party: Party,
    actor: discord.User | discord.Member,
    action: str,
) -> None:
    """Raises `PartyError.permission_denied` unless `actor` is a party leader or server admin."""
    if actor.id in party.leader_ids:
        return
    if await is_actor_server_admin(ctx=ctx, actor=actor):
        return
    raise PartyError.permission_denied(
        action=action,
        alias=party.alias,
        is_leaderless=(len(party.leader_ids) == 0),
    )


def _ensure_guild_member_target(*, target: object, guild_id: int) -> int:
    """Verifies `target` is a `discord.Member` belonging to `guild_id` and returns its user ID."""
    if not isinstance(target, discord.Member):
        raw_id = getattr(target, "id", None)
        if isinstance(raw_id, int) and not isinstance(raw_id, bool):
            raise PartyError.member_not_found(user_id=raw_id)
        raise TypeError("targets must contain discord.Member instances")
    target_guild_id = getattr(getattr(target, "guild", None), "id", None)
    if isinstance(target_guild_id, int) and not isinstance(target_guild_id, bool) and target_guild_id != guild_id:
        raise PartyError.member_not_found(user_id=target.id)
    return target.id


def resolve_guild_member_targets(
    *,
    targets: Sequence[discord.Member],
    guild_id: int,
    action: str,
) -> tuple[tuple[int, ...], dict[int, discord.Member]]:
    """Validates and deduplicates non-bot `discord.Member` targets belonging to `guild_id`."""
    if not targets:
        raise ValueError("targets must contain at least one target")

    deduped_ids: list[int] = []
    targets_by_id: dict[int, discord.Member] = {}
    seen_ids: set[int] = set()
    for target in targets:
        target_id = _ensure_guild_member_target(target=target, guild_id=guild_id)
        if is_bot_or_system_user(target):
            raise PartyError.bot_target(user=target, action=action)
        if target_id not in seen_ids:
            seen_ids.add(target_id)
            deduped_ids.append(target_id)
            targets_by_id[target_id] = target
    return tuple(deduped_ids), targets_by_id


async def _resolve_party_id(
    *,
    ctx: PartyActionContext,
    party: PartyRef,
    delete_expired_on_alias: bool = False,
    action: str | None = None,
) -> tuple[UUID, str | None, Party | None]:
    match party:
        case PartyById(party_id=party_id):
            return party_id, None, None
        case PartyByAlias(alias=alias):
            normalized_alias = validate_party_alias(alias=alias)
            current_now = resolve_now(curr_time=ctx.curr_time)
            loaded = await get_party(
                curr_time=current_now,
                server_id=ctx.guild_id,
                alias=normalized_alias,
                include_expired=not delete_expired_on_alias,
            )
            if loaded is None:
                raise PartyError.not_found(alias=normalized_alias)
            ensure_standard_party(party=loaded, action=action)
            return loaded.id, normalized_alias, loaded
        case _:
            assert_never(party)


async def _fetch_party_by_id(
    *,
    ctx: PartyActionContext,
    party_oid: UUID,
    delete_expired: bool,
    curr_time: datetime,
    expired_out: list[ExpiredPartyMembers] | None = None,
) -> Party | None:
    if delete_expired:
        prune_res = await delete_expired_party_members(
            curr_time=curr_time,
            server_id=ctx.guild_id,
            party_id=party_oid,
        )
        if expired_out is not None and prune_res.expired_by_party:
            expired_out.extend(prune_res.expired_by_party)
    return await get_party(
        curr_time=curr_time,
        server_id=ctx.guild_id,
        party_id=party_oid,
        include_expired=not delete_expired,
    )


async def load_party(
    *,
    ctx: PartyActionContext,
    party: PartyRef,
    action: str | None = None,
) -> Party:
    """Loads a party by ID or alias, lazily pruning expired temporary members if present."""
    party_oid, expected_alias, preloaded = await _resolve_party_id(
        ctx=ctx,
        party=party,
        delete_expired_on_alias=False,
        action=action,
    )
    loaded = preloaded
    if loaded is None:
        loaded = await _fetch_party_by_id(
            ctx=ctx,
            party_oid=party_oid,
            delete_expired=False,
            curr_time=resolve_now(curr_time=ctx.curr_time),
        )
    if loaded is None:
        raise PartyError.not_found(alias=expected_alias, party_id=str(party_oid))
    ensure_standard_party(party=loaded, action=action)

    current_now = resolve_now(curr_time=ctx.curr_time)
    if any(member.expires_at is not None and member.expires_at <= current_now for member in loaded.members):
        expired_out: list[ExpiredPartyMembers] = []
        async with ctx.locks.acquire((ctx.guild_id, str(party_oid))):
            prune_now = resolve_now(curr_time=ctx.curr_time)
            cleaned = await _fetch_party_by_id(
                ctx=ctx,
                party_oid=party_oid,
                delete_expired=True,
                curr_time=prune_now,
                expired_out=expired_out,
            )
        prune_warnings = await unassign_expired_entries_reconciled(
            ctx=ctx,
            expired_entries=expired_out,
        )
        if prune_warnings:
            logger.warning(
                "Failed to unassign expired party role during party lookup for party %s in server %s: %s",
                party_oid,
                ctx.guild_id,
                ", ".join(prune_warnings),
            )
        if cleaned is None or (expected_alias is not None and cleaned.alias != expected_alias):
            resolved_party_id = None if expected_alias is not None else str(party_oid)
            raise PartyError.not_found(alias=expected_alias, party_id=resolved_party_id)
        return cleaned

    return loaded


async def _load_locked_party(
    *,
    ctx: PartyActionContext,
    party_oid: UUID,
    expected_alias: str | None,
    curr_time: datetime,
    expired_out: list[ExpiredPartyMembers],
    action: str | None = None,
) -> Party:
    loaded = await _fetch_party_by_id(
        ctx=ctx,
        party_oid=party_oid,
        delete_expired=True,
        curr_time=curr_time,
        expired_out=expired_out,
    )
    if loaded is None or (expected_alias is not None and loaded.alias != expected_alias):
        resolved_party_id = None if expected_alias is not None else str(party_oid)
        raise PartyError.not_found(alias=expected_alias, party_id=resolved_party_id)
    ensure_standard_party(party=loaded, action=action)
    return loaded


async def _reconcile_locked_expired_roles(
    *,
    ctx: PartyActionContext,
    expired_out: Sequence[ExpiredPartyMembers],
    raised: bool,
    expired_warnings_out: list[PartyRoleWarningCode] | None,
    party_label: str,
) -> None:
    if not expired_out:
        return
    prune_warnings = await unassign_expired_entries_reconciled(
        ctx=ctx,
        expired_entries=expired_out,
    )
    if prune_warnings:
        if not raised and expired_warnings_out is not None:
            expired_warnings_out.extend(prune_warnings)
        else:
            logger.warning(
                "Failed to unassign expired party role after locked access for %s in server %s: %s",
                party_label,
                ctx.guild_id,
                ", ".join(prune_warnings),
            )


@asynccontextmanager
async def acquire_locked_party(
    *,
    ctx: PartyActionContext,
    party: PartyRef,
    expired_warnings_out: list[PartyRoleWarningCode] | None = None,
    action: str | None = None,
) -> AsyncIterator[tuple[UUID, str | None, Party, datetime]]:
    """Acquires the per-party lock, prunes expired members, and reconciles their roles after release."""
    party_oid, expected_alias, _ = await _resolve_party_id(
        ctx=ctx,
        party=party,
        delete_expired_on_alias=False,
        action=action,
    )
    expired_out: list[ExpiredPartyMembers] = []
    raised = False
    try:
        async with ctx.locks.acquire((ctx.guild_id, str(party_oid))):
            locked_now = resolve_now(curr_time=ctx.curr_time)
            loaded = await _load_locked_party(
                ctx=ctx,
                party_oid=party_oid,
                expected_alias=expected_alias,
                curr_time=locked_now,
                expired_out=expired_out,
                action=action,
            )
            yield party_oid, expected_alias, loaded, locked_now
    except BaseException:
        raised = True
        raise
    finally:
        await _reconcile_locked_expired_roles(
            ctx=ctx,
            expired_out=expired_out,
            raised=raised,
            expired_warnings_out=expired_warnings_out,
            party_label=f"party {party_oid}",
        )


def _ensure_distinct_party_refs(*, from_party: PartyRef, to_party: PartyRef) -> None:
    """Rejects obvious same-party moves before querying the database."""
    if isinstance(from_party, PartyByAlias) and isinstance(to_party, PartyByAlias):
        norm_from = validate_party_alias(alias=from_party.alias)
        norm_to = validate_party_alias(alias=to_party.alias)
        if norm_from == norm_to:
            raise PartyError.same_party(alias=norm_from)
    elif (
        isinstance(from_party, PartyById)
        and isinstance(to_party, PartyById)
        and from_party.party_id == to_party.party_id
    ):
        raise PartyError.same_party()


@asynccontextmanager
async def acquire_locked_parties(
    *,
    ctx: PartyActionContext,
    from_party: PartyRef,
    to_party: PartyRef,
    expired_warnings_out: list[PartyRoleWarningCode] | None = None,
    action: str | None = None,
) -> AsyncIterator[tuple[Party, Party, datetime]]:
    """Acquires locks for two distinct parties in sorted ID order, prunes expired members, and reconciles roles."""
    _ensure_distinct_party_refs(from_party=from_party, to_party=to_party)

    from_oid, from_expected_alias, _ = await _resolve_party_id(
        ctx=ctx,
        party=from_party,
        delete_expired_on_alias=False,
        action=action,
    )
    to_oid, to_expected_alias, _ = await _resolve_party_id(
        ctx=ctx,
        party=to_party,
        delete_expired_on_alias=False,
        action=action,
    )
    if from_oid == to_oid:
        if from_expected_alias is not None and to_expected_alias is not None:
            raise PartyError.not_found(alias=from_expected_alias)
        raise PartyError.same_party(alias=from_expected_alias or to_expected_alias)

    first_oid, second_oid = sorted((from_oid, to_oid), key=str)
    expired_out: list[ExpiredPartyMembers] = []
    raised = False
    try:
        async with (
            ctx.locks.acquire((ctx.guild_id, str(first_oid))),
            ctx.locks.acquire((ctx.guild_id, str(second_oid))),
        ):
            locked_now = resolve_now(curr_time=ctx.curr_time)
            loaded_from = await _load_locked_party(
                ctx=ctx,
                party_oid=from_oid,
                expected_alias=from_expected_alias,
                curr_time=locked_now,
                expired_out=expired_out,
                action=action,
            )
            loaded_to = await _load_locked_party(
                ctx=ctx,
                party_oid=to_oid,
                expected_alias=to_expected_alias,
                curr_time=locked_now,
                expired_out=expired_out,
                action=action,
            )
            yield loaded_from, loaded_to, locked_now
    except BaseException:
        raised = True
        raise
    finally:
        await _reconcile_locked_expired_roles(
            ctx=ctx,
            expired_out=expired_out,
            raised=raised,
            expired_warnings_out=expired_warnings_out,
            party_label=f"parties {from_oid}, {to_oid}",
        )
