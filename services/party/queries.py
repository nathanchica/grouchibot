import logging
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Final, Literal, NoReturn

import discord

from data.party.constants import (
    DEFAULT_PARTY_MEMBERS_PAGE_SIZE,
    DEFAULT_PARTY_PAGE_SIZE,
    PartyCategory,
)
from data.party.models import Party
from data.party.mutations import delete_expired_party_members
from data.party.queries import get_parties, get_party_members, get_party_summary
from data.party.types import ExpiredPartyMembers, PartyListEntry, PartySummary
from services.common import resolve_now
from services.context import GuildContext
from services.party.common import is_actor_server_admin, to_party_ctx
from services.party.errors import PartyError
from services.party.role_sync import unassign_expired_entries_reconciled
from services.party.types import (
    PartyActionContext,
    PartyCommandScope,
    PartyId,
    PartyInfoCardData,
    PartyListViewData,
    PartyMembersViewData,
    PartyRef,
    PartyRoleWarningCode,
)
from services.party.validation import validate_party_alias
from utils.user import resolve_display_names

logger = logging.getLogger(__name__)

MAX_PARTY_AUTOCOMPLETE_RESULTS: Final[int] = 25
PartyAutocompleteScope = Literal["all", "member", "leader"]


def build_party_summary(*, party: Party) -> PartySummary:
    """Builds a `PartySummary` directly from an in-memory `Party` ORM model."""
    return PartySummary(
        party_id=party.id,
        server_id=party.server_id,
        name=party.name,
        alias=party.alias,
        category=party.category,
        access=party.access,
        description=party.description,
        leader_ids=tuple(party.leader_ids),
        member_count=len(party.members),
        role_id=party.role_id,
    )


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
    list_page = await get_parties(
        server_id=ctx.guild_id,
        curr_time=resolve_now(now=ctx.now),
        page=page,
        page_size=page_size,
        categories=categories,
        member_user_id=member_user_id,
        leader_user_id=leader_user_id,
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
            ctx.guild_id,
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
    curr_time = resolve_now(now=party_ctx.now)
    summary = await get_party_summary(
        server_id=party_ctx.guild_id,
        curr_time=curr_time,
        party_id=normalized_oid,
        alias=validated_alias,
    )
    if summary is not None:
        async with party_ctx.locks.acquire((party_ctx.guild_id, str(summary.party_id))):
            prune_res = await delete_expired_party_members(
                curr_time=curr_time,
                server_id=party_ctx.guild_id,
                party_id=summary.party_id,
            )
        if prune_res.expired_by_party:
            expired_out.extend(prune_res.expired_by_party)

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
    """Loads one 15-member roster page (leaders first) from the database and resolves names only for that page."""
    if isinstance(page_size, bool) or page_size <= 0:
        raise ValueError("page_size must be positive")

    party_ctx = to_party_ctx(ctx=ctx)
    normalized_oid, validated_alias = _normalize_party_lookup_args(party=party)
    expired_out: list[ExpiredPartyMembers] = []
    curr_time = resolve_now(now=party_ctx.now)
    summary = await get_party_summary(
        server_id=party_ctx.guild_id,
        curr_time=curr_time,
        party_id=normalized_oid,
        alias=validated_alias,
    )
    if summary is None:
        members_page = None
    else:
        async with party_ctx.locks.acquire((party_ctx.guild_id, str(summary.party_id))):
            prune_res = await delete_expired_party_members(
                curr_time=curr_time,
                server_id=party_ctx.guild_id,
                party_id=summary.party_id,
            )
        if prune_res.expired_by_party:
            expired_out.extend(prune_res.expired_by_party)
        members_page = await get_party_members(
            server_id=party_ctx.guild_id,
            curr_time=curr_time,
            party_id=summary.party_id,
            page=page,
            page_size=page_size,
        )

    role_warnings = await unassign_expired_entries_reconciled(
        ctx=party_ctx,
        expired_entries=expired_out,
    )
    if summary is None or members_page is None:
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
        summary=replace(summary, member_count=members_page.total_count),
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

    target_user_id = member_user_id if member_user_id is not None else user.id
    list_page = await get_parties(
        server_id=ctx.guild_id,
        curr_time=resolve_now(now=ctx.now),
        page=0,
        page_size=limit,
        alias_prefix=prefix,
        exclude_alias=exclude_alias,
        member_user_id=target_user_id if db_scope == "member" else None,
        leader_user_id=target_user_id if db_scope == "leader" else None,
    )
    return list(list_page.entries)
