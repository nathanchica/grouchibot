from collections.abc import Iterable, Sequence

from data import client
from data.common.clock import pin_clock
from data.common.pagination import compute_page_bounds
from data.common.types import SnowflakeInput, UUIDInput
from data.common.validators import (
    normalize_optional_snowflake,
    normalize_snowflake,
    normalize_snowflakes,
    normalize_uuid,
    validate_bool,
    validate_int,
    validate_positive_int,
)
from data.party import executors
from data.party.constants import DEFAULT_PARTY_MEMBERS_PAGE_SIZE, DEFAULT_PARTY_PAGE_SIZE, PartyCategory
from data.party.models import Party
from data.party.types import PartyListPage, PartyMembersPage, PartyRoleSnapshot, PartySummary
from data.party.validators import (
    resolve_party_lookup_args,
    validate_party_alias,
    validate_party_alias_prefix,
    validate_party_category,
)


async def handle_get_party(
    *,
    server_id: SnowflakeInput | None = None,
    party_id: UUIDInput | None = None,
    alias: str | None = None,
    include_expired: bool = False,
) -> Party | None:
    """Validates lookup args and fetches a single `Party` by UUID or `(server_id, alias)`."""
    normalized_server_id, normalized_party_id, normalized_alias = resolve_party_lookup_args(
        server_id=server_id,
        party_id=party_id,
        alias=alias,
        require_server_id=False,
    )
    validated_include_expired = validate_bool(include_expired, field_name="include_expired")

    async with client.get_session() as session:
        return await executors.select_party(
            session=session,
            server_id=normalized_server_id,
            party_id=normalized_party_id,
            alias=normalized_alias,
            include_expired=validated_include_expired,
        )


async def handle_get_parties(
    *,
    server_id: SnowflakeInput,
    page: int = 0,
    page_size: int = DEFAULT_PARTY_PAGE_SIZE,
    categories: Sequence[PartyCategory | str] | None = None,
    alias_prefix: str = "",
    exclude_alias: str | None = None,
    member_user_id: SnowflakeInput | None = None,
    leader_user_id: SnowflakeInput | None = None,
) -> PartyListPage:
    """Validates list filters and loads a paginated slice of parties ordered by `alias`."""
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")
    validated_page = validate_int(page, field_name="page")
    validated_page_size = validate_positive_int(page_size, field_name="page_size")

    normalized_categories: list[PartyCategory] | None = None
    if categories is not None:
        if isinstance(categories, str | bytes) or not isinstance(categories, Sequence):
            raise TypeError("categories must be a sequence of PartyCategory values, not a string")
        deduped = list(dict.fromkeys(validate_party_category(cat) for cat in categories))
        normalized_categories = deduped or None

    normalized_prefix = validate_party_alias_prefix(alias_prefix)
    if normalized_prefix is None:
        return PartyListPage(
            entries=(),
            page=0,
            page_size=validated_page_size,
            total_count=0,
            total_pages=1,
        )

    normalized_exclude = validate_party_alias(exclude_alias, allow_reserved=True) if exclude_alias is not None else None
    normalized_member_id = normalize_optional_snowflake(member_user_id, field_name="member_user_id")
    normalized_leader_id = normalize_optional_snowflake(leader_user_id, field_name="leader_user_id")

    with pin_clock():
        async with client.get_session() as session:
            total_count = await executors.count_parties(
                session=session,
                server_id=normalized_server_id,
                categories=normalized_categories,
                alias_prefix=normalized_prefix,
                exclude_alias=normalized_exclude,
                member_user_id=normalized_member_id,
                leader_user_id=normalized_leader_id,
            )
            bounds = compute_page_bounds(
                total_count=total_count,
                page=validated_page,
                page_size=validated_page_size,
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
                server_id=normalized_server_id,
                offset=bounds.offset,
                limit=bounds.page_size,
                categories=normalized_categories,
                alias_prefix=normalized_prefix,
                exclude_alias=normalized_exclude,
                member_user_id=normalized_member_id,
                leader_user_id=normalized_leader_id,
            )

    return PartyListPage(
        entries=tuple(entries),
        page=bounds.page,
        page_size=bounds.page_size,
        total_count=bounds.total_count,
        total_pages=bounds.total_pages,
    )


async def handle_get_party_summary(
    *,
    server_id: SnowflakeInput,
    party_id: UUIDInput | None = None,
    alias: str | None = None,
) -> PartySummary | None:
    """Validates lookup args and returns compact party metadata and active member count."""
    normalized_server_id, normalized_party_id, normalized_alias = resolve_party_lookup_args(
        server_id=server_id,
        party_id=party_id,
        alias=alias,
        require_server_id=True,
    )
    assert normalized_server_id is not None

    async with client.get_session() as session:
        return await executors.select_party_summary(
            session=session,
            server_id=normalized_server_id,
            party_id=normalized_party_id,
            alias=normalized_alias,
        )


async def handle_get_party_members(
    *,
    server_id: SnowflakeInput,
    party_id: UUIDInput | None = None,
    alias: str | None = None,
    page: int = 0,
    page_size: int = DEFAULT_PARTY_MEMBERS_PAGE_SIZE,
    include_expired: bool = False,
    leaders_first: bool = True,
) -> PartyMembersPage | None:
    """Validates lookup/pagination args and returns a paginated slice of party members."""
    normalized_server_id, normalized_party_id, normalized_alias = resolve_party_lookup_args(
        server_id=server_id,
        party_id=party_id,
        alias=alias,
        require_server_id=True,
    )
    assert normalized_server_id is not None
    validated_page = validate_int(page, field_name="page")
    validated_page_size = validate_positive_int(page_size, field_name="page_size")
    validated_include_expired = validate_bool(include_expired, field_name="include_expired")
    validated_leaders_first = validate_bool(leaders_first, field_name="leaders_first")

    with pin_clock():
        async with client.get_session() as session:
            resolved_party_id = await executors.resolve_party_id(
                session=session,
                server_id=normalized_server_id,
                party_id=normalized_party_id,
                alias=normalized_alias,
            )
            if resolved_party_id is None:
                return None

            total_count = await executors.count_party_members(
                session=session,
                party_id=resolved_party_id,
                include_expired=validated_include_expired,
            )
            bounds = compute_page_bounds(
                total_count=total_count,
                page=validated_page,
                page_size=validated_page_size,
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
                include_expired=validated_include_expired,
                leaders_first=validated_leaders_first,
            )

    return PartyMembersPage(
        members=tuple(members),
        page=bounds.page,
        page_size=bounds.page_size,
        total_count=bounds.total_count,
        total_pages=bounds.total_pages,
    )


async def handle_get_party_role_snapshot(
    *,
    party_id: UUIDInput,
    server_id: SnowflakeInput,
    user_ids: Sequence[SnowflakeInput] | None = None,
) -> PartyRoleSnapshot | None:
    """Validates inputs and returns an authoritative snapshot for party role reconciliation."""
    normalized_party_id = normalize_uuid(party_id, field_name="party_id")
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")
    normalized_user_ids = (
        normalize_snowflakes(user_ids, field_name="user_id", param_name="user_ids") if user_ids is not None else None
    )

    async with client.get_session() as session:
        return await executors.select_party_role_snapshot(
            session=session,
            party_id=normalized_party_id,
            server_id=normalized_server_id,
            user_ids=normalized_user_ids,
        )


async def handle_get_party_role_ids(
    *,
    server_id: SnowflakeInput,
    role_ids: Iterable[SnowflakeInput] | None = None,
) -> list[int]:
    """Validates inputs and returns managed party role IDs in `server_id`."""
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")
    normalized_roles: list[int] | None = None
    if role_ids is not None:
        normalized_roles = normalize_snowflakes(role_ids, field_name="role_id", param_name="role_ids")
        if not normalized_roles:
            return []

    async with client.get_session() as session:
        return await executors.select_party_role_ids(
            session=session,
            server_id=normalized_server_id,
            role_ids=normalized_roles,
        )
