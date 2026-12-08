import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime

import discord

from data.party.mutations import delete_expired_party_members as pg_delete_expired_party_members
from data.party.queries import get_party as pg_get_party
from db.models import Party
from db.parties.common import resolve_now
from db.parties.queries import get_party_by_alias, get_party_by_id
from db.parties.types import ExpiredPartyMembers, PartyId
from services.common import authorize_server_admin
from services.context import GuildContext
from services.data_adapters import to_expired_party_members_tuple, to_party
from services.errors import AdminPermissionError
from services.party.errors import PartyError
from services.party.role_sync import unassign_expired_entries_reconciled
from services.party.types import DEFAULT_PARTY_LOCKS, PartyActionContext, PartyRef, PartyRoleWarningCode
from services.party.validation import validate_party_alias
from utils.experimentation import FeatureFlag, is_feature_enabled
from utils.user import is_bot_or_system_user

logger = logging.getLogger(__name__)


def to_party_ctx(*, ctx: GuildContext) -> PartyActionContext:
    """Returns `ctx` when it is already a `PartyActionContext`, or attaches default party locks."""
    if isinstance(ctx, PartyActionContext):
        return ctx
    return PartyActionContext(
        db=ctx.db,
        guild_id=ctx.guild_id,
        guild=ctx.guild,
        bot=ctx.bot,
        now=ctx.now,
        locks=DEFAULT_PARTY_LOCKS,
    )


async def is_actor_server_admin(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
) -> bool:
    """Returns True if `actor` has server admin privileges in `ctx.guild_id`."""
    try:
        await authorize_server_admin(db=ctx.db, guild_id=ctx.guild_id, user=actor)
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
    if str(actor.id) in party.leader_ids:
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
) -> tuple[tuple[str, ...], dict[str, discord.Member]]:
    """Validates and deduplicates non-bot `discord.Member` targets belonging to `guild_id`."""
    if not targets:
        raise ValueError("targets must contain at least one target")

    deduped_ids: list[str] = []
    targets_by_id: dict[str, discord.Member] = {}
    seen_ids: set[str] = set()
    for target in targets:
        target_id = _ensure_guild_member_target(target=target, guild_id=guild_id)
        if is_bot_or_system_user(target):
            raise PartyError.bot_target(user=target, action=action)
        target_id_str = str(target_id)
        if target_id_str not in seen_ids:
            seen_ids.add(target_id_str)
            deduped_ids.append(target_id_str)
            targets_by_id[target_id_str] = target
    return tuple(deduped_ids), targets_by_id


async def _resolve_party_id(
    *,
    ctx: PartyActionContext,
    party: PartyRef,
    delete_expired_on_alias: bool = False,
) -> tuple[PartyId, str | None, Party | None]:
    if party.party_id is not None:
        return party.party_id, None, None
    assert party.alias is not None
    normalized_alias = validate_party_alias(alias=party.alias)
    if is_feature_enabled(FeatureFlag.USE_POSTGRES):
        current_now = resolve_now(now=ctx.now)
        pg_loaded = await pg_get_party(
            curr_time=current_now,
            server_id=ctx.server_id,
            alias=normalized_alias,
            include_expired=not delete_expired_on_alias,
        )
        loaded = None if pg_loaded is None else to_party(party=pg_loaded)
    else:
        loaded = await get_party_by_alias(
            db=ctx.db,
            server_id=ctx.server_id,
            alias=normalized_alias,
            delete_expired=delete_expired_on_alias,
            now=ctx.now,
        )
    if loaded is None:
        raise PartyError.not_found(alias=normalized_alias)
    if loaded.id is None:
        raise RuntimeError(f"Party '{normalized_alias}' is missing _id")
    return loaded.id, normalized_alias, loaded


async def _fetch_party_by_id_postgres(
    *,
    ctx: PartyActionContext,
    party_oid: PartyId,
    delete_expired: bool,
    now: datetime,
    expired_out: list[ExpiredPartyMembers] | None = None,
) -> Party | None:
    if delete_expired:
        prune_res = await pg_delete_expired_party_members(
            curr_time=now,
            server_id=ctx.server_id,
            party_id=party_oid,
        )
        if expired_out is not None and prune_res.expired_by_party:
            expired_out.extend(to_expired_party_members_tuple(entries=prune_res.expired_by_party))
    pg_loaded = await pg_get_party(
        curr_time=now,
        server_id=ctx.server_id,
        party_id=party_oid,
        include_expired=not delete_expired,
    )
    return None if pg_loaded is None else to_party(party=pg_loaded)


async def load_party(
    *,
    ctx: PartyActionContext,
    party: PartyRef,
) -> Party:
    """Loads a party by ID or alias, lazily pruning expired temporary members if present."""
    use_postgres = is_feature_enabled(FeatureFlag.USE_POSTGRES)
    party_oid, expected_alias, preloaded = await _resolve_party_id(
        ctx=ctx,
        party=party,
        delete_expired_on_alias=False,
    )
    loaded = preloaded
    if loaded is None:
        if use_postgres:
            loaded = await _fetch_party_by_id_postgres(
                ctx=ctx,
                party_oid=party_oid,
                delete_expired=False,
                now=resolve_now(now=ctx.now),
            )
        else:
            loaded = await get_party_by_id(
                db=ctx.db,
                party_id=party_oid,
                server_id=ctx.server_id,
                delete_expired=False,
                now=ctx.now,
            )
    if loaded is None:
        raise PartyError.not_found(alias=expected_alias, party_id=str(party_oid))

    current_now = resolve_now(now=ctx.now)
    if any(member.expires_at is not None and member.expires_at <= current_now for member in loaded.members):
        expired_out: list[ExpiredPartyMembers] = []
        async with ctx.locks.acquire((ctx.server_id, str(party_oid))):
            prune_now = resolve_now(now=ctx.now)
            if use_postgres:
                cleaned = await _fetch_party_by_id_postgres(
                    ctx=ctx,
                    party_oid=party_oid,
                    delete_expired=True,
                    now=prune_now,
                    expired_out=expired_out,
                )
            else:
                cleaned = await get_party_by_id(
                    db=ctx.db,
                    party_id=party_oid,
                    server_id=ctx.server_id,
                    delete_expired=True,
                    now=prune_now,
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
                ctx.server_id,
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
    party_oid: PartyId,
    expected_alias: str | None,
    now: datetime,
    expired_out: list[ExpiredPartyMembers],
) -> Party:
    if is_feature_enabled(FeatureFlag.USE_POSTGRES):
        loaded = await _fetch_party_by_id_postgres(
            ctx=ctx,
            party_oid=party_oid,
            delete_expired=True,
            now=now,
            expired_out=expired_out,
        )
    else:
        loaded = await get_party_by_id(
            db=ctx.db,
            party_id=party_oid,
            server_id=ctx.server_id,
            delete_expired=True,
            now=now,
            expired_out=expired_out,
        )
    if loaded is None or (expected_alias is not None and loaded.alias != expected_alias):
        resolved_party_id = None if expected_alias is not None else str(party_oid)
        raise PartyError.not_found(alias=expected_alias, party_id=resolved_party_id)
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
                ctx.server_id,
                ", ".join(prune_warnings),
            )


@asynccontextmanager
async def acquire_locked_party(
    *,
    ctx: PartyActionContext,
    party: PartyRef,
    expired_warnings_out: list[PartyRoleWarningCode] | None = None,
) -> AsyncIterator[tuple[PartyId, str | None, Party, datetime]]:
    """Acquires the per-party lock, prunes expired members, and reconciles their roles after release."""
    party_oid, expected_alias, _ = await _resolve_party_id(
        ctx=ctx,
        party=party,
        delete_expired_on_alias=False,
    )
    expired_out: list[ExpiredPartyMembers] = []
    raised = False
    try:
        async with ctx.locks.acquire((ctx.server_id, str(party_oid))):
            locked_now = resolve_now(now=ctx.now)
            loaded = await _load_locked_party(
                ctx=ctx,
                party_oid=party_oid,
                expected_alias=expected_alias,
                now=locked_now,
                expired_out=expired_out,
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


@asynccontextmanager
async def acquire_locked_parties(
    *,
    ctx: PartyActionContext,
    from_party: PartyRef,
    to_party: PartyRef,
    expired_warnings_out: list[PartyRoleWarningCode] | None = None,
) -> AsyncIterator[tuple[Party, Party, datetime]]:
    """Acquires locks for two distinct parties in sorted ID order, prunes expired members, and reconciles roles."""
    if from_party.alias is not None and to_party.alias is not None:
        norm_from = validate_party_alias(alias=from_party.alias)
        norm_to = validate_party_alias(alias=to_party.alias)
        if norm_from == norm_to:
            raise PartyError.same_party(alias=norm_from)
    elif from_party.party_id is not None and to_party.party_id is not None and from_party.party_id == to_party.party_id:
        raise PartyError.same_party()

    from_oid, from_expected_alias, _ = await _resolve_party_id(
        ctx=ctx,
        party=from_party,
        delete_expired_on_alias=False,
    )
    to_oid, to_expected_alias, _ = await _resolve_party_id(
        ctx=ctx,
        party=to_party,
        delete_expired_on_alias=False,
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
            ctx.locks.acquire((ctx.server_id, str(first_oid))),
            ctx.locks.acquire((ctx.server_id, str(second_oid))),
        ):
            locked_now = resolve_now(now=ctx.now)
            loaded_from = await _load_locked_party(
                ctx=ctx,
                party_oid=from_oid,
                expected_alias=from_expected_alias,
                now=locked_now,
                expired_out=expired_out,
            )
            loaded_to = await _load_locked_party(
                ctx=ctx,
                party_oid=to_oid,
                expected_alias=to_expected_alias,
                now=locked_now,
                expired_out=expired_out,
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
