from dataclasses import dataclass
from typing import Final, Self

from bson import ObjectId

from db.constants import PartyAccess, PartyCategory, PartyMembershipType
from db.parties.common import normalize_party_object_id
from db.parties.types import UNSET, UnsetType
from services.context import GuildContext
from utils.lock import KeyedAsyncLock

DEFAULT_PARTY_LOCKS: Final[KeyedAsyncLock[tuple[str, str]]] = KeyedAsyncLock()


@dataclass(frozen=True, slots=True)
class PartyActionContext(GuildContext):
    """GuildContext extended with per-party concurrency locks."""

    locks: KeyedAsyncLock[tuple[str, str]] = DEFAULT_PARTY_LOCKS


@dataclass(frozen=True, slots=True)
class PartyRef:
    """Unambiguous party lookup target: either immutable `party_id` or user-supplied `alias`."""

    party_id: ObjectId | None = None
    alias: str | None = None

    def __post_init__(self) -> None:
        if (self.party_id is None) == (self.alias is None):
            raise ValueError("Exactly one of party_id or alias must be provided")
        if self.party_id is not None and not isinstance(self.party_id, ObjectId):
            object.__setattr__(self, "party_id", normalize_party_object_id(self.party_id))

    @classmethod
    def by_id(cls, party_id: ObjectId | str) -> Self:
        """Creates a PartyRef targeting an immutable party ObjectId."""
        return cls(party_id=normalize_party_object_id(party_id))

    @classmethod
    def by_alias(cls, alias: str) -> Self:
        """Creates a PartyRef targeting a user-supplied party alias (validated in service actions)."""
        return cls(alias=alias)


@dataclass(frozen=True, slots=True)
class CreatePartyInput:
    """Validated-on-service-entry payload for creating a new party."""

    name: str
    alias: str
    category: PartyCategory | str
    access: PartyAccess | str = PartyAccess.PUBLIC
    description: str | None = None
    creator_bio: str | None = None


@dataclass(frozen=True, slots=True)
class EditPartyInput:
    """Partial update payload for editing party metadata (omitted fields stay UNSET)."""

    name: str | UnsetType = UNSET
    alias: str | UnsetType = UNSET
    category: PartyCategory | str | UnsetType = UNSET
    access: PartyAccess | str | UnsetType = UNSET
    description: str | UnsetType | None = UNSET


@dataclass(frozen=True, slots=True)
class JoinPartyInput:
    """Payload for joining a party as a permanent or temporary member."""

    membership_type: PartyMembershipType | str = PartyMembershipType.PERMANENT
    raw_duration: str | None = None
    bio: str | None = None


DEFAULT_JOIN_PARTY_INPUT: Final[JoinPartyInput] = JoinPartyInput()
