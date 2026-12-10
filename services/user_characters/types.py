from dataclasses import dataclass
from enum import StrEnum

from data.user_characters.constants import USER_MAX_CHARACTERS
from data.user_characters.models import UserCharacter
from services.classicrank.types import ClassicRankLookupResult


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


@dataclass(frozen=True, slots=True)
class AddUserCharacterResult:
    """Outcome of registering a new character for a user."""

    character: UserCharacter


@dataclass(frozen=True, slots=True)
class RemoveUserCharacterResult:
    """Outcome of removing a registered character for a user."""

    character: UserCharacter
