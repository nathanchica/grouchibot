"""Pure frozen DTOs for user character registration and unregistered-member snapshots."""

from dataclasses import dataclass

from domain.classicrank.models import ClassicRankLookupResult


@dataclass(frozen=True, slots=True)
class FoundCharacterRegistration:
    """Pre-validated character registration with a matching ClassicRank profile."""

    character_name: str
    lookup_result: ClassicRankLookupResult


@dataclass(frozen=True, slots=True)
class MissingCharacterRegistration:
    """Pre-validated character registration where ClassicRank did not find the character."""

    character_name: str


@dataclass(frozen=True, slots=True)
class UnavailableCharacterRegistration:
    """Pre-validated character registration where ClassicRank could not be reached."""

    character_name: str


type PrepareAddUserCharacterResult = (
    FoundCharacterRegistration | MissingCharacterRegistration | UnavailableCharacterRegistration
)


@dataclass(frozen=True, slots=True)
class UnregisteredServerMemberEntry:
    """Single server member who currently has no registered characters."""

    user_id: int
    display_name: str


@dataclass(frozen=True, slots=True)
class UnregisteredServerMembersSnapshot:
    """Server members (optionally filtered by a role) who do not have a registered character."""

    server_id: int
    entries: tuple[UnregisteredServerMemberEntry, ...] = ()
    role_id: int | None = None
    eligible_member_count: int = 0
    member_cache_incomplete: bool = False
