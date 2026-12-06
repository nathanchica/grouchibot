import logging
from collections.abc import Mapping, Sequence
from typing import NoReturn

import discord
from bson import ObjectId

from db.constants import PartyCategory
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
    PartyListEntry,
)
from services.context import GuildContext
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


def _normalize_party_lookup_args(*, party: PartyRef) -> tuple[ObjectId | None, str | None]:
    if party.party_id is not None:
        return party.party_id, None
    assert party.alias is not None
    return None, validate_party_alias(alias=party.alias)


def _raise_party_read_not_found(
    *,
    ctx: PartyActionContext,
    party_oid: ObjectId | None,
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
