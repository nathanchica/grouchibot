from dataclasses import dataclass
from enum import StrEnum

from data.classicrank.types import ClassicRankCharacter
from data.user_characters.constants import USER_MAX_CHARACTERS
from data.user_characters.models import UserCharacter
from services.classicrank.types import ClassicRankBatchLookupResult, ClassicRankLookupResult


class CharacterAddLookupStatus(StrEnum):
    """Outcome of the ClassicRank lookup performed before confirming character registration."""

    FOUND = "found"
    NOT_FOUND = "not_found"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class PrepareAddUserCharacterResult:
    """Pre-validated character registration payload used to render the confirmation prompt."""

    character_name: str
    lookup_status: CharacterAddLookupStatus
    lookup_result: ClassicRankLookupResult | None = None

    def __post_init__(self) -> None:
        if self.lookup_status is CharacterAddLookupStatus.FOUND and self.lookup_result is None:
            raise ValueError("lookup_result is required when lookup_status is FOUND")
        if self.lookup_status is not CharacterAddLookupStatus.FOUND and self.lookup_result is not None:
            raise ValueError("lookup_result must be None unless lookup_status is FOUND")


@dataclass(frozen=True, slots=True)
class UserCharactersSnapshot:
    """User's registered characters ordered oldest-first along with capacity metadata."""

    user_id: int
    characters: tuple[UserCharacter, ...]
    max_characters: int = USER_MAX_CHARACTERS
    classicrank_lookup: ClassicRankBatchLookupResult | None = None

    def get_classicrank_character(self, *, name: str) -> ClassicRankCharacter | None:
        """Returns the resolved ClassicRank character profile for `name`, if available."""
        if self.classicrank_lookup is None:
            return None
        lookup_result = self.classicrank_lookup.get(name=name)
        return lookup_result.character if lookup_result is not None else None


@dataclass(frozen=True, slots=True)
class ServerCharacterEntry:
    """Single registered character belonging to a server member, enriched with optional ClassicRank data."""

    user_id: int
    display_name: str
    character: UserCharacter
    classicrank_character: ClassicRankCharacter | None = None

    @property
    def character_name(self) -> str:
        """Returns the registered character name."""
        return self.character.name

    @property
    def character_job(self) -> str | None:
        """Returns the cached ClassicRank job, or None when uncached or unset."""
        return self.classicrank_character.job if self.classicrank_character is not None else None

    @property
    def character_level(self) -> int | None:
        """Returns the cached ClassicRank level, or None when uncached."""
        return self.classicrank_character.level if self.classicrank_character is not None else None


@dataclass(frozen=True, slots=True)
class ServerCharactersSnapshot:
    """All registered characters belonging to current members of a Discord server."""

    server_id: int
    entries: tuple[ServerCharacterEntry, ...] = ()


@dataclass(frozen=True, slots=True)
class AddUserCharacterResult:
    """Outcome of registering a new character for a user."""

    character: UserCharacter


@dataclass(frozen=True, slots=True)
class RemoveUserCharacterResult:
    """Outcome of removing a registered character for a user."""

    character: UserCharacter
