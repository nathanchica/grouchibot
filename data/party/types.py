from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from data.common.types import SnowflakeInput
from data.party.constants import PartyAccess, PartyCategory, PartyKind, PartyMembershipType
from data.party.models import Party, PartyMember


@dataclass(frozen=True)
class PermanentMembership:
    """Permanent party membership update target (clears `expires_at`)."""

    __slots__ = ()


@dataclass(frozen=True, slots=True)
class TemporaryMembership:
    """Temporary party membership update target expiring at `expires_at`."""

    expires_at: datetime


PartyMembershipUpdate = PermanentMembership | TemporaryMembership


@dataclass(frozen=True, slots=True)
class CreatePartyMemberInput:
    """Input payload describing a party member entry to create."""

    user_id: SnowflakeInput
    membership_type: PartyMembershipType | str = PartyMembershipType.PERMANENT
    bio: str | None = None
    expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class PartyListEntry:
    """Compact party summary row used for paginated server lists and prefix searches."""

    party_id: UUID
    server_id: int
    name: str
    alias: str
    category: PartyCategory
    access: PartyAccess
    member_count: int
    leader_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class PartyListPage:
    """Paginated slice of parties for a server sorted alphabetically by alias."""

    entries: tuple[PartyListEntry, ...]
    page: int
    page_size: int
    total_count: int
    total_pages: int


@dataclass(frozen=True, slots=True)
class PartySummary:
    """Metadata, leader IDs, and active member count for a party."""

    party_id: UUID
    server_id: int
    name: str
    alias: str
    category: PartyCategory
    access: PartyAccess
    description: str | None
    leader_ids: tuple[int, ...]
    member_count: int
    role_id: int | None = None
    channel_id: int | None = None
    party_kind: PartyKind = PartyKind.STANDARD


@dataclass(frozen=True, slots=True)
class PartyMembersPage:
    """Paginated slice of members for a party."""

    members: tuple[PartyMember, ...]
    page: int
    page_size: int
    total_count: int
    total_pages: int


@dataclass(frozen=True, slots=True)
class PartyRoleSnapshot:
    """Minimal authoritative snapshot for reconciling a party's external role."""

    alias: str
    role_id: int | None
    active_member_ids: frozenset[int] = frozenset()
    party_kind: PartyKind = PartyKind.STANDARD


@dataclass(frozen=True, slots=True)
class ExpiredPartyMembers:
    """Expired temporary member user IDs deleted from a single party."""

    server_id: int
    party_id: UUID
    alias: str
    role_id: int | None
    user_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class UpdatePartyResult:
    """Outcome of updating party metadata and pruning any expired members."""

    party: Party
    expired_entries: tuple[ExpiredPartyMembers, ...] = ()


@dataclass(frozen=True, slots=True)
class CreatePartyMembersResult:
    """Outcome of creating one or more member rows on a party."""

    party: Party
    created_user_ids: tuple[int, ...]
    skipped_user_ids: tuple[int, ...]
    expired_entries: tuple[ExpiredPartyMembers, ...] = ()


@dataclass(frozen=True, slots=True)
class DeletePartyMemberResult:
    """Outcome of deleting a member from a party."""

    party: Party
    deleted: bool
    expired_entries: tuple[ExpiredPartyMembers, ...] = ()


@dataclass(frozen=True, slots=True)
class UpdatePartyMemberResult:
    """Outcome of updating a party member's persisted fields."""

    party: Party
    found: bool
    expired_entries: tuple[ExpiredPartyMembers, ...] = ()


@dataclass(frozen=True, slots=True)
class CreatePartyLeadersResult:
    """Outcome of creating one or more leader rows on a party."""

    party: Party
    created_user_ids: tuple[int, ...]
    skipped_user_ids: tuple[int, ...]
    expired_entries: tuple[ExpiredPartyMembers, ...] = ()


@dataclass(frozen=True, slots=True)
class DeletePartyLeadersResult:
    """Outcome of deleting one or more leader rows from a party."""

    party: Party
    deleted_user_ids: tuple[int, ...]
    skipped_user_ids: tuple[int, ...]
    expired_entries: tuple[ExpiredPartyMembers, ...] = ()


@dataclass(frozen=True, slots=True)
class DeleteExpiredPartyMembersResult:
    """Counts of parties updated, expired temporary members deleted, and per-party expired IDs."""

    parties_updated: int
    members_deleted: int
    expired_by_party: tuple[ExpiredPartyMembers, ...] = ()


@dataclass(frozen=True, slots=True)
class MovePartyMemberResult:
    """Outcome of moving a member between parties (or adding to destination when absent from source)."""

    from_party: Party
    to_party: Party
    removed_from_source: bool
    added_to_destination: bool
    expired_entries: tuple[ExpiredPartyMembers, ...] = ()
