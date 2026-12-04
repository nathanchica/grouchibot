import re
from dataclasses import dataclass
from typing import Final, Literal

from bson import ObjectId

from db.constants import PARTY_ALIAS_MAX_LENGTH, PartyAccess, PartyCategory
from db.models import Party, PartyMember

DEFAULT_PARTY_PAGE_SIZE: Final[int] = 25
MAX_PARTY_AUTOCOMPLETE_RESULTS: Final[int] = 25
DEFAULT_CAS_MAX_ATTEMPTS: Final[int] = 5

PartyAutocompleteScope = Literal["all", "member", "host"]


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
    "host_id": 1,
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
    host_id: str | None


@dataclass(frozen=True, slots=True)
class PartyListPage:
    """Paginated slice of parties for a server sorted alphabetically by alias."""

    entries: tuple[PartyListEntry, ...]
    page: int
    page_size: int
    total_count: int
    total_pages: int


@dataclass(frozen=True, slots=True)
class PartyMembersPage:
    """Paginated party details with a 25-member roster slice and total member count."""

    party_id: ObjectId | None
    server_id: str
    name: str
    alias: str
    category: PartyCategory
    access: PartyAccess
    description: str | None
    host_id: str | None
    members: tuple[PartyMember, ...]
    page: int
    page_size: int
    total_count: int
    total_pages: int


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
    previous_host_id: str | None
    new_host_id: str | None


@dataclass(frozen=True, slots=True)
class UpdatePartyMemberResult:
    """Outcome of updating a member's bio and/or permanent upgrade."""

    party: Party
    found: bool
    upgraded: bool


@dataclass(frozen=True, slots=True)
class UpdatePartyHostResult:
    """Outcome of manually reassigning a party's host."""

    party: Party
    target_is_member: bool
    changed: bool
    previous_host_id: str | None


@dataclass(frozen=True, slots=True)
class DeleteExpiredMembersResult:
    """Counts of parties updated and expired temporary members deleted."""

    parties_updated: int
    members_deleted: int
