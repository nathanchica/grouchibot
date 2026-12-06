import re
from dataclasses import dataclass
from typing import Final, Literal

from bson import ObjectId

from db.constants import PARTY_ALIAS_MAX_LENGTH, PARTY_MEMBERS_PAGE_SIZE, PartyAccess, PartyCategory
from db.models import Party, PartyMember

DEFAULT_PARTY_PAGE_SIZE: Final[int] = 25
DEFAULT_PARTY_MEMBERS_PAGE_SIZE: Final[int] = PARTY_MEMBERS_PAGE_SIZE
MAX_PARTY_AUTOCOMPLETE_RESULTS: Final[int] = 25
DEFAULT_CAS_MAX_ATTEMPTS: Final[int] = 5

PartyAutocompleteScope = Literal["all", "member", "leader"]


class UnsetType:
    """Sentinel type distinguishing omitted optional update fields from explicit None."""


UNSET: Final[UnsetType] = UnsetType()
ALIAS_PREFIX_RE = re.compile(rf"[a-z0-9_-]{{1,{PARTY_ALIAS_MAX_LENGTH}}}")
PARTY_LIST_PROJECTION: Final[dict[str, int]] = {
    "_id": 1,
    "server_id": 1,
    "name": 1,
    "alias": 1,
    "category": 1,
    "access": 1,
    "leader_ids": 1,
    "members.expires_at": 1,
}


@dataclass(frozen=True, slots=True)
class PartyListEntry:
    """Compact party summary row used for paginated server lists and autocomplete."""

    party_id: ObjectId | None
    server_id: str
    name: str
    alias: str
    category: PartyCategory
    access: PartyAccess
    member_count: int
    leader_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PartyListPage:
    """Paginated slice of parties for a server sorted alphabetically by alias."""

    entries: tuple[PartyListEntry, ...]
    page: int
    page_size: int
    total_count: int
    total_pages: int


@dataclass(frozen=True, slots=True)
class PartyInfoSummary:
    """Metadata, active leader IDs, and total member count for the Party Info card."""

    party_id: ObjectId | None
    server_id: str
    name: str
    alias: str
    category: PartyCategory
    access: PartyAccess
    description: str | None
    leader_ids: tuple[str, ...]
    member_count: int
    role_id: str | None = None


@dataclass(frozen=True, slots=True)
class PartyMembersPage:
    """Paginated party details with a member roster slice and total member count."""

    party_id: ObjectId | None
    server_id: str
    name: str
    alias: str
    category: PartyCategory
    access: PartyAccess
    description: str | None
    leader_ids: tuple[str, ...]
    members: tuple[PartyMember, ...]
    page: int
    page_size: int
    total_count: int
    total_pages: int
    role_id: str | None = None


@dataclass(frozen=True, slots=True)
class AddPartyMembersResult:
    """Outcome of adding one or more permanent members to a party."""

    party: Party
    added_user_ids: tuple[str, ...]
    skipped_user_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DeletePartyMemberResult:
    """Outcome of deleting a member from a party."""

    party: Party
    deleted: bool
    was_leader: bool
    became_leaderless: bool


@dataclass(frozen=True, slots=True)
class UpdatePartyMemberResult:
    """Outcome of updating a member's bio and/or permanent upgrade."""

    party: Party
    found: bool
    upgraded: bool


@dataclass(frozen=True, slots=True)
class PromotePartyLeadersResult:
    """Outcome of promoting one or more permanent party members to leader."""

    party: Party
    promoted_user_ids: tuple[str, ...]
    already_leader_user_ids: tuple[str, ...]
    not_member_user_ids: tuple[str, ...]
    temporary_member_user_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DemotePartyLeadersResult:
    """Outcome of demoting one or more party leaders back to regular members."""

    party: Party
    demoted_user_ids: tuple[str, ...]
    not_leader_user_ids: tuple[str, ...]
    not_member_user_ids: tuple[str, ...]
    became_leaderless: bool


@dataclass(frozen=True, slots=True)
class ExpiredPartyMembers:
    """Expired temporary member user IDs pruned from a single party."""

    server_id: str
    party_id: ObjectId | None
    alias: str
    role_id: str | None
    user_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DeleteExpiredMembersResult:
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
    was_source_leader: bool
    source_became_leaderless: bool
    expired_entries: tuple[ExpiredPartyMembers, ...] = ()


@dataclass(frozen=True, slots=True)
class PartyRoleSyncState:
    """Minimal authoritative DB snapshot for reconciling a party's Discord role."""

    alias: str
    role_id: str | None
    active_member_ids: frozenset[str] = frozenset()
