import logging
from collections.abc import Mapping, Sequence
from typing import NoReturn

import discord

from data.party.mutations import delete_expired_party_members as pg_delete_expired_party_members
from data.party.queries import (
    get_parties as pg_get_parties,
)
from data.party.queries import (
    get_party_members as pg_get_party_members,
)
from data.party.queries import (
    get_party_summary as pg_get_party_summary,
)
from db.constants import PartyCategory
from db.parties.common import resolve_now
from db.parties.queries import (
    get_party_autocomplete_candidates,
    get_party_info,
    get_party_members_page,
    get_server_parties_page,
)
from db.parties.types import (
    DEFAULT_PARTY_MEMBERS_PAGE_SIZE,
    DEFAULT_PARTY_PAGE_SIZE,
    MAX_PARTY_AUTOCOMPLETE_RESULTS,
    ExpiredPartyMembers,
    PartyAutocompleteScope,
    PartyId,
    PartyListEntry,
)
from services.context import GuildContext
from services.data_adapters import (
    to_expired_party_members_tuple,
    to_party_info_summary,
    to_party_list_entry,
    to_party_list_page,
    to_party_members_page,
)
from services.party.common import is_actor_server_admin, to_party_ctx
from services.party.errors import PartyError
from services.party.role_sync import unassign_expired_entries_reconciled
from services.party.types import (
    PartyActionContext,
    PartyCommandScope,
    PartyInfoCardData,
    PartyListViewData,
    PartyMembersViewData,
    PartyRef,
    PartyRoleWarningCode,
)
from services.party.validation import validate_party_alias
from utils.experimentation import FeatureFlag, is_feature_enabled
from utils.user import resolve_display_names

logger = logging.getLogger(__name__)


async def load_server_parties_page(
    *,
    ctx: GuildContext,
    page: int = 0,
    page_size: int = DEFAULT_PARTY_PAGE_SIZE,
    categories: Sequence[PartyCategory | str] | None = None,
    member_user_id: int | None = None,
    leader_user_id: int | None = None,
) -> PartyListViewData:
    """Loads one alphabetical page of server parties.

    When both `member_user_id` and `leader_user_id` are provided, they combine as a union
    (active membership OR leadership), intersected with `categories` if provided.
    """
    if is_feature_enabled(FeatureFlag.USE_POSTGRES):
        normalized_categories = (
            [category.value if isinstance(category, PartyCategory) else category for category in categories]
            if categories is not None
            else None
        )
        pg_page = await pg_get_parties(
            server_id=ctx.server_id,
            curr_time=resolve_now(now=ctx.now),
            page=page,
            page_size=page_size,
            categories=normalized_categories,
            member_user_id=member_user_id,
            leader_user_id=leader_user_id,
        )
        return PartyListViewData(page=to_party_list_page(page=pg_page))

    list_page = await get_server_parties_page(
        db=ctx.db,
        server_id=ctx.server_id,
        page=page,
        page_size=page_size,
        categories=categories,
        member_user_id=str(member_user_id) if member_user_id is not None else None,
        leader_user_id=str(leader_user_id) if leader_user_id is not None else None,
        now=ctx.now,
    )
    return PartyListViewData(page=list_page)


def _normalize_party_lookup_args(*, party: PartyRef) -> tuple[PartyId | None, str | None]:
    if party.party_id is not None:
        return party.party_id, None
    assert party.alias is not None
    return None, validate_party_alias(alias=party.alias)


def _raise_party_read_not_found(
    *,
    ctx: PartyActionContext,
    party_oid: PartyId | None,
    alias: str | None,
    role_warnings: Sequence[PartyRoleWarningCode],
) -> NoReturn:
    if role_warnings:
        logger.warning(
            "Failed to unassign expired party role for missing/renamed party %r in server %s: %s",
            alias or str(party_oid),
            ctx.server_id,
            ", ".join(role_warnings),
        )
    resolved_party_id = None if alias is not None else str(party_oid)
    raise PartyError.not_found(alias=alias, party_id=resolved_party_id)


async def load_party_info_card(
    *,
    ctx: GuildContext,
    party: PartyRef,
    existing_display_names: Mapping[str, str] | None = None,
) -> PartyInfoCardData:
    """Loads party metadata, leader list, and member count for `PartyInfoView`."""
    party_ctx = to_party_ctx(ctx=ctx)
    normalized_oid, validated_alias = _normalize_party_lookup_args(party=party)

    expired_out: list[ExpiredPartyMembers] = []
    if is_feature_enabled(FeatureFlag.USE_POSTGRES):
        curr_time = resolve_now(now=party_ctx.now)
        pg_summary = await pg_get_party_summary(
            server_id=party_ctx.server_id,
            curr_time=curr_time,
            party_id=normalized_oid,
            alias=validated_alias,
        )
        if pg_summary is None:
            summary = None
        else:
            async with party_ctx.locks.acquire((party_ctx.server_id, str(pg_summary.party_id))):
                prune_res = await pg_delete_expired_party_members(
                    curr_time=curr_time,
                    server_id=party_ctx.server_id,
                    party_id=pg_summary.party_id,
                )
            if prune_res.expired_by_party:
                expired_out.extend(to_expired_party_members_tuple(entries=prune_res.expired_by_party))
            summary = to_party_info_summary(summary=pg_summary)
    else:
        summary = await get_party_info(
            db=party_ctx.db,
            server_id=party_ctx.server_id,
            party_id=normalized_oid,
            alias=validated_alias,
            now=party_ctx.now,
            party_locks=party_ctx.locks,
            expired_out=expired_out,
        )
    role_warnings = await unassign_expired_entries_reconciled(
        ctx=party_ctx,
        expired_entries=expired_out,
    )
    if summary is None:
        _raise_party_read_not_found(
            ctx=party_ctx,
            party_oid=normalized_oid,
            alias=validated_alias,
            role_warnings=role_warnings,
        )

    display_names = await resolve_display_names(
        guild=party_ctx.guild,
        bot=party_ctx.bot,
        user_ids=summary.leader_ids,
        existing=existing_display_names,
    )
    return PartyInfoCardData(
        summary=summary,
        display_names=display_names,
        role_warnings=role_warnings,
    )


async def load_party_members_page(
    *,
    ctx: GuildContext,
    party: PartyRef,
    page: int = 0,
    page_size: int = DEFAULT_PARTY_MEMBERS_PAGE_SIZE,
    existing_display_names: Mapping[str, str] | None = None,
) -> PartyMembersViewData:
    """Loads one 15-member roster page (leaders first) from db and resolves names only for that page."""
    if isinstance(page_size, bool) or page_size <= 0:
        raise ValueError("page_size must be positive")

    party_ctx = to_party_ctx(ctx=ctx)
    normalized_oid, validated_alias = _normalize_party_lookup_args(party=party)
    expired_out: list[ExpiredPartyMembers] = []
    if is_feature_enabled(FeatureFlag.USE_POSTGRES):
        curr_time = resolve_now(now=party_ctx.now)
        pg_summary = await pg_get_party_summary(
            server_id=party_ctx.server_id,
            curr_time=curr_time,
            party_id=normalized_oid,
            alias=validated_alias,
        )
        if pg_summary is None:
            members_page = None
        else:
            async with party_ctx.locks.acquire((party_ctx.server_id, str(pg_summary.party_id))):
                prune_res = await pg_delete_expired_party_members(
                    curr_time=curr_time,
                    server_id=party_ctx.server_id,
                    party_id=pg_summary.party_id,
                )
            if prune_res.expired_by_party:
                expired_out.extend(to_expired_party_members_tuple(entries=prune_res.expired_by_party))
            pg_members_page = await pg_get_party_members(
                server_id=party_ctx.server_id,
                curr_time=curr_time,
                party_id=pg_summary.party_id,
                page=page,
                page_size=page_size,
            )
            members_page = (
                None if pg_members_page is None else to_party_members_page(summary=pg_summary, page=pg_members_page)
            )
    else:
        members_page = await get_party_members_page(
            db=party_ctx.db,
            server_id=party_ctx.server_id,
            party_id=normalized_oid,
            alias=validated_alias,
            page=page,
            page_size=page_size,
            now=party_ctx.now,
            party_locks=party_ctx.locks,
            expired_out=expired_out,
        )
    role_warnings = await unassign_expired_entries_reconciled(
        ctx=party_ctx,
        expired_entries=expired_out,
    )
    if members_page is None:
        _raise_party_read_not_found(
            ctx=party_ctx,
            party_oid=normalized_oid,
            alias=validated_alias,
            role_warnings=role_warnings,
        )

    target_user_ids = [member.user_id for member in members_page.members]
    display_names = await resolve_display_names(
        guild=party_ctx.guild,
        bot=party_ctx.bot,
        user_ids=target_user_ids,
        existing=existing_display_names,
    )
    return PartyMembersViewData(
        page=members_page,
        display_names=display_names,
        role_warnings=role_warnings,
    )


async def load_party_autocomplete_candidates(
    *,
    ctx: GuildContext,
    user: discord.User | discord.Member,
    scope: PartyCommandScope = "all",
    prefix: str = "",
    limit: int = MAX_PARTY_AUTOCOMPLETE_RESULTS,
    member_user_id: int | None = None,
    exclude_alias: str | None = None,
) -> list[PartyListEntry]:
    """Returns up to 25 matching parties filtered by command permission scope.

    `member_user_id` is only supported when `scope == "member"` and overrides `user.id`.
    """
    if member_user_id is not None and scope != "member":
        raise ValueError("member_user_id is only supported when scope is 'member'")
    if scope == "leader_or_admin":
        is_admin = await is_actor_server_admin(ctx=ctx, actor=user)
        db_scope: PartyAutocompleteScope = "all" if is_admin else "leader"
    elif scope in {"all", "member"}:
        db_scope = scope
    else:
        raise ValueError(f"Unsupported autocomplete scope {scope!r}")

    target_user_id = str(member_user_id) if member_user_id is not None else str(user.id)
    if is_feature_enabled(FeatureFlag.USE_POSTGRES):
        pg_page = await pg_get_parties(
            server_id=ctx.server_id,
            curr_time=resolve_now(now=ctx.now),
            page=0,
            page_size=limit,
            alias_prefix=prefix,
            exclude_alias=exclude_alias,
            member_user_id=target_user_id if db_scope == "member" else None,
            leader_user_id=target_user_id if db_scope == "leader" else None,
        )
        return [to_party_list_entry(entry=entry) for entry in pg_page.entries]
    return await get_party_autocomplete_candidates(
        db=ctx.db,
        server_id=ctx.server_id,
        prefix=prefix,
        scope=db_scope,
        user_id=target_user_id,
        limit=limit,
        exclude_alias=exclude_alias,
        now=ctx.now,
    )
