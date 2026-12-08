from __future__ import annotations

from collections.abc import Sequence

from data.common.types import UNSET as PG_UNSET
from data.config.models import ServerConfig as PgServerConfig
from data.fame.models import FameCard as PgFameCard
from data.fame.types import UserFameTotalsPage
from data.party.models import Party as PgParty
from data.party.models import PartyMember as PgPartyMember
from data.party.types import (
    DeleteExpiredPartyMembersResult as PgDeleteExpiredPartyMembersResult,
)
from data.party.types import (
    ExpiredPartyMembers as PgExpiredPartyMembers,
)
from data.party.types import (
    PartyListEntry as PgPartyListEntry,
)
from data.party.types import (
    PartyListPage as PgPartyListPage,
)
from data.party.types import (
    PartyMembersPage as PgPartyMembersPage,
)
from data.party.types import (
    PartyRoleSnapshot,
)
from data.party.types import (
    PartySummary as PgPartySummary,
)
from data.timeout.models import UserTimeout as PgUserTimeout
from db.constants import (
    EmbedColor,
    PartyAccess,
    PartyCategory,
    PartyMembershipType,
)
from db.fame import FameBoardEntry, FameBoardPage
from db.models import FameCard, Party, PartyMember, ServerConfig, UserTimeout
from db.parties.types import (
    UNSET as DB_UNSET,
)
from db.parties.types import (
    DeleteExpiredMembersResult,
    ExpiredPartyMembers,
    PartyInfoSummary,
    PartyListEntry,
    PartyListPage,
    PartyMembersPage,
    PartyRoleSyncState,
)


def to_pg_unset[T](value: T) -> T | object:
    """Translates Mongo-layer `UNSET` sentinels into Postgres-layer `UNSET` sentinels."""
    if value is DB_UNSET:
        return PG_UNSET
    return value


def _optional_str(value: int | None) -> str | None:
    return None if value is None else str(value)


def to_server_config(*, config: PgServerConfig) -> ServerConfig:
    """Converts a Postgres `ServerConfig` ORM model into the service `ServerConfig` DTO."""
    return ServerConfig(
        server_id=str(config.server_id),
        embed_color=EmbedColor(config.embed_color.value),
        admin_role_ids=[str(role_id) for role_id in config.admin_role_ids],
        blocked_role_ids=[str(role_id) for role_id in config.blocked_role_ids],
        party_divider_role_id=_optional_str(config.party_divider_role_id),
        fame_emoji_id=config.fame_emoji_id,
        defame_emoji_id=config.defame_emoji_id,
    )


def to_user_timeout(*, timeout: PgUserTimeout) -> UserTimeout:
    """Converts a Postgres `UserTimeout` ORM model into the service `UserTimeout` DTO."""
    return UserTimeout(
        server_id=str(timeout.server_id),
        user_id=str(timeout.user_id),
        moderator_id=str(timeout.moderator_id),
        created_at=timeout.created_at,
        expires_at=timeout.expires_at,
    )


def to_fame_card(*, card: PgFameCard) -> FameCard:
    """Converts a Postgres `FameCard` ORM model into the service `FameCard` DTO."""
    return FameCard(
        card_id=card.card_id.hex,
        server_id=str(card.server_id),
        actor_id=str(card.actor_id),
        target_ids=[str(user_id) for user_id in card.target_ids],
        action=card.action.value,
        created_at=card.created_at,
        expires_at=card.expires_at,
    )


def to_fame_board_page(*, page: UserFameTotalsPage) -> FameBoardPage:
    """Converts a Postgres `UserFameTotalsPage` into a `FameBoardPage` DTO."""
    return FameBoardPage(
        entries=tuple(
            FameBoardEntry(
                user_id=str(entry.user_id),
                total_fame=entry.total_fame,
                delta_7d=entry.delta,
            )
            for entry in page.entries
        ),
        page=page.page,
        page_size=page.page_size,
        total_count=page.total_count,
        total_pages=page.total_pages,
    )


def to_party_member(*, member: PgPartyMember) -> PartyMember:
    """Converts a Postgres `PartyMember` ORM model into a `PartyMember` DTO."""
    return PartyMember(
        user_id=str(member.user_id),
        membership_type=PartyMembershipType(member.membership_type.value),
        bio=member.bio,
        joined_at=member.joined_at,
        expires_at=member.expires_at,
    )


def to_party(*, party: PgParty) -> Party:
    """Converts a Postgres `Party` ORM model into the service `Party` DTO."""
    return Party(
        id=party.id,
        server_id=str(party.server_id),
        name=party.name,
        alias=party.alias,
        category=PartyCategory(party.category.value),
        access=PartyAccess(party.access.value),
        description=party.description,
        role_id=_optional_str(party.role_id),
        leader_ids=[str(user_id) for user_id in party.leader_ids],
        members=[to_party_member(member=member) for member in party.members],
        created_by=str(party.created_by),
        created_at=party.created_at,
        updated_at=party.updated_at,
    )


def to_party_list_entry(*, entry: PgPartyListEntry) -> PartyListEntry:
    """Converts a Postgres `PartyListEntry` into a service `PartyListEntry` DTO."""
    return PartyListEntry(
        party_id=entry.party_id,
        server_id=str(entry.server_id),
        name=entry.name,
        alias=entry.alias,
        category=PartyCategory(entry.category.value),
        access=PartyAccess(entry.access.value),
        member_count=entry.member_count,
        leader_ids=tuple(str(user_id) for user_id in entry.leader_ids),
    )


def to_party_list_page(*, page: PgPartyListPage) -> PartyListPage:
    """Converts a Postgres `PartyListPage` into a service `PartyListPage` DTO."""
    return PartyListPage(
        entries=tuple(to_party_list_entry(entry=entry) for entry in page.entries),
        page=page.page,
        page_size=page.page_size,
        total_count=page.total_count,
        total_pages=page.total_pages,
    )


def to_party_info_summary(*, summary: PgPartySummary) -> PartyInfoSummary:
    """Converts a Postgres `PartySummary` into a `PartyInfoSummary` DTO."""
    return PartyInfoSummary(
        party_id=summary.party_id,
        server_id=str(summary.server_id),
        name=summary.name,
        alias=summary.alias,
        category=PartyCategory(summary.category.value),
        access=PartyAccess(summary.access.value),
        description=summary.description,
        leader_ids=tuple(str(user_id) for user_id in summary.leader_ids),
        member_count=summary.member_count,
        role_id=_optional_str(summary.role_id),
    )


def to_party_members_page(*, summary: PgPartySummary, page: PgPartyMembersPage) -> PartyMembersPage:
    """Combines a Postgres `PartySummary` and `PartyMembersPage` into a service `PartyMembersPage` DTO."""
    return PartyMembersPage(
        party_id=summary.party_id,
        server_id=str(summary.server_id),
        name=summary.name,
        alias=summary.alias,
        category=PartyCategory(summary.category.value),
        access=PartyAccess(summary.access.value),
        description=summary.description,
        leader_ids=tuple(str(user_id) for user_id in summary.leader_ids),
        members=tuple(to_party_member(member=member) for member in page.members),
        page=page.page,
        page_size=page.page_size,
        total_count=page.total_count,
        total_pages=page.total_pages,
        role_id=_optional_str(summary.role_id),
    )


def to_party_role_sync_state(*, snapshot: PartyRoleSnapshot) -> PartyRoleSyncState:
    """Converts a Postgres `PartyRoleSnapshot` into a `PartyRoleSyncState` DTO."""
    return PartyRoleSyncState(
        alias=snapshot.alias,
        role_id=_optional_str(snapshot.role_id),
        active_member_ids=frozenset(str(user_id) for user_id in snapshot.active_member_ids),
    )


def to_expired_party_members(*, entry: PgExpiredPartyMembers) -> ExpiredPartyMembers:
    """Converts a Postgres `ExpiredPartyMembers` record into the service `ExpiredPartyMembers` DTO."""
    return ExpiredPartyMembers(
        server_id=str(entry.server_id),
        party_id=entry.party_id,
        alias=entry.alias,
        role_id=_optional_str(entry.role_id),
        user_ids=tuple(str(user_id) for user_id in entry.user_ids),
    )


def to_expired_party_members_tuple(*, entries: Sequence[PgExpiredPartyMembers]) -> tuple[ExpiredPartyMembers, ...]:
    """Converts a sequence of Postgres `ExpiredPartyMembers` entries into service DTOs."""
    return tuple(to_expired_party_members(entry=entry) for entry in entries)


def to_delete_expired_members_result(*, result: PgDeleteExpiredPartyMembersResult) -> DeleteExpiredMembersResult:
    """Converts a Postgres `DeleteExpiredPartyMembersResult` into `DeleteExpiredMembersResult`."""
    return DeleteExpiredMembersResult(
        parties_updated=result.parties_updated,
        members_deleted=result.members_deleted,
        expired_by_party=to_expired_party_members_tuple(entries=result.expired_by_party),
    )
