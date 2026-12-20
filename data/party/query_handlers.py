from collections.abc import Iterable, Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from data.common.pagination import compute_page_bounds
from data.common.retry import run_read
from data.party import executors
from data.party.constants import DEFAULT_PARTY_MEMBERS_PAGE_SIZE, DEFAULT_PARTY_PAGE_SIZE, PartyCategory, PartyKind
from data.party.models import Party
from data.party.types import PartyListPage, PartyMembersPage, PartyRoleSnapshot, PartySummary
from data.party.validators import (
    GetPartiesInput,
    GetPartyInput,
    GetPartyMembersInput,
    GetPartyRoleIdsInput,
    GetPartyRoleSnapshotInput,
    GetPartySummaryInput,
)


async def handle_get_party(
    *,
    curr_time: datetime,
    server_id: int | None = None,
    party_id: UUID | None = None,
    alias: str | None = None,
    include_expired: bool = False,
) -> Party | None:
    """Validates lookup args and fetches a single `Party` by UUID or `(server_id, alias)`."""
    params = GetPartyInput(
        curr_time=curr_time,
        server_id=server_id,
        party_id=party_id,
        alias=alias,
        include_expired=include_expired,
    )

    async def _read(session: AsyncSession) -> Party | None:
        return await executors.select_party(
            session=session,
            curr_time=params.curr_time,
            server_id=params.server_id,
            party_id=params.party_id,
            alias=params.alias,
            include_expired=params.include_expired,
        )

    return await run_read(_read)


async def handle_get_parties(
    *,
    server_id: int,
    curr_time: datetime,
    page: int = 0,
    page_size: int = DEFAULT_PARTY_PAGE_SIZE,
    categories: Sequence[PartyCategory | str] | None = None,
    alias_prefix: str = "",
    exclude_alias: str | None = None,
    member_user_id: int | None = None,
    leader_user_id: int | None = None,
    party_kind: PartyKind | None = PartyKind.STANDARD,
) -> PartyListPage:
    """Validates list filters and loads a paginated slice of parties ordered by `alias`."""
    # Validate via model_validate so Sequence[PartyCategory | str] coerces cleanly without ignores.
    params = GetPartiesInput.model_validate(
        {
            "server_id": server_id,
            "curr_time": curr_time,
            "page": page,
            "page_size": page_size,
            "categories": categories,
            "alias_prefix": alias_prefix,
            "exclude_alias": exclude_alias,
            "member_user_id": member_user_id,
            "leader_user_id": leader_user_id,
            "party_kind": party_kind,
        }
    )

    alias_prefix_filter = params.alias_prefix
    if alias_prefix_filter is None or params.categories == []:
        return PartyListPage(
            entries=(),
            page=0,
            page_size=params.page_size,
            total_count=0,
            total_pages=1,
        )

    async def _read(session: AsyncSession) -> PartyListPage:
        total_count = await executors.count_parties(
            session=session,
            server_id=params.server_id,
            curr_time=params.curr_time,
            categories=params.categories,
            alias_prefix=alias_prefix_filter,
            exclude_alias=params.exclude_alias,
            member_user_id=params.member_user_id,
            leader_user_id=params.leader_user_id,
            party_kind=params.party_kind,
        )
        bounds = compute_page_bounds(
            total_count=total_count,
            page=params.page,
            page_size=params.page_size,
        )
        if bounds.total_count == 0:
            return PartyListPage(
                entries=(),
                page=bounds.page,
                page_size=bounds.page_size,
                total_count=0,
                total_pages=bounds.total_pages,
            )

        entries = await executors.select_parties_page(
            session=session,
            server_id=params.server_id,
            offset=bounds.offset,
            limit=bounds.page_size,
            curr_time=params.curr_time,
            categories=params.categories,
            alias_prefix=alias_prefix_filter,
            exclude_alias=params.exclude_alias,
            member_user_id=params.member_user_id,
            leader_user_id=params.leader_user_id,
            party_kind=params.party_kind,
        )
        return PartyListPage(
            entries=tuple(entries),
            page=bounds.page,
            page_size=bounds.page_size,
            total_count=bounds.total_count,
            total_pages=bounds.total_pages,
        )

    return await run_read(_read)


async def handle_get_party_summary(
    *,
    server_id: int,
    curr_time: datetime,
    party_id: UUID | None = None,
    alias: str | None = None,
) -> PartySummary | None:
    """Validates lookup args and returns compact party metadata and active member count."""
    params = GetPartySummaryInput(
        server_id=server_id,
        curr_time=curr_time,
        party_id=party_id,
        alias=alias,
    )

    async def _read(session: AsyncSession) -> PartySummary | None:
        return await executors.select_party_summary(
            session=session,
            server_id=params.server_id,
            curr_time=params.curr_time,
            party_id=params.party_id,
            alias=params.alias,
        )

    return await run_read(_read)


async def handle_get_party_members(
    *,
    server_id: int,
    curr_time: datetime,
    party_id: UUID | None = None,
    alias: str | None = None,
    page: int = 0,
    page_size: int = DEFAULT_PARTY_MEMBERS_PAGE_SIZE,
    include_expired: bool = False,
    leaders_first: bool = True,
) -> PartyMembersPage | None:
    """Validates lookup/pagination args and returns a paginated slice of party members."""
    params = GetPartyMembersInput(
        server_id=server_id,
        curr_time=curr_time,
        party_id=party_id,
        alias=alias,
        page=page,
        page_size=page_size,
        include_expired=include_expired,
        leaders_first=leaders_first,
    )

    async def _read(session: AsyncSession) -> PartyMembersPage | None:
        resolved_party_id = await executors.resolve_party_id(
            session=session,
            server_id=params.server_id,
            party_id=params.party_id,
            alias=params.alias,
        )
        if resolved_party_id is None:
            return None

        total_count = await executors.count_party_members(
            session=session,
            party_id=resolved_party_id,
            curr_time=params.curr_time,
            include_expired=params.include_expired,
        )
        bounds = compute_page_bounds(
            total_count=total_count,
            page=params.page,
            page_size=params.page_size,
        )
        if bounds.total_count == 0:
            return PartyMembersPage(
                members=(),
                page=bounds.page,
                page_size=bounds.page_size,
                total_count=0,
                total_pages=bounds.total_pages,
            )

        members = await executors.select_party_members_page(
            session=session,
            party_id=resolved_party_id,
            offset=bounds.offset,
            limit=bounds.page_size,
            curr_time=params.curr_time,
            include_expired=params.include_expired,
            leaders_first=params.leaders_first,
        )
        return PartyMembersPage(
            members=tuple(members),
            page=bounds.page,
            page_size=bounds.page_size,
            total_count=bounds.total_count,
            total_pages=bounds.total_pages,
        )

    return await run_read(_read)


async def handle_get_party_role_snapshot(
    *,
    party_id: UUID,
    server_id: int,
    curr_time: datetime,
    user_ids: Sequence[int] | None = None,
) -> PartyRoleSnapshot | None:
    """Validates inputs and returns an authoritative snapshot for party role reconciliation."""
    params = GetPartyRoleSnapshotInput.model_validate(
        {
            "party_id": party_id,
            "server_id": server_id,
            "curr_time": curr_time,
            "user_ids": user_ids,
        }
    )

    async def _read(session: AsyncSession) -> PartyRoleSnapshot | None:
        return await executors.select_party_role_snapshot(
            session=session,
            party_id=params.party_id,
            server_id=params.server_id,
            curr_time=params.curr_time,
            user_ids=params.user_ids,
        )

    return await run_read(_read)


async def handle_get_party_role_ids(
    *,
    server_id: int,
    role_ids: Iterable[int] | None = None,
) -> list[int]:
    """Validates inputs and returns managed party role IDs in `server_id`."""
    params = GetPartyRoleIdsInput.model_validate({"server_id": server_id, "role_ids": role_ids})
    if params.role_ids == []:
        return []

    async def _read(session: AsyncSession) -> list[int]:
        return await executors.select_party_role_ids(
            session=session,
            server_id=params.server_id,
            role_ids=params.role_ids,
        )

    return await run_read(_read)


async def handle_get_next_party_member_expiration() -> datetime | None:
    """Returns the earliest non-null temporary party member expiration timestamp across all parties."""

    async def _read(session: AsyncSession) -> datetime | None:
        return await executors.select_next_party_member_expiration(session=session)

    return await run_read(_read)
