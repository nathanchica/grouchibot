from dataclasses import dataclass

from data.user_characters.constants import USER_MAX_CHARACTERS
from data.user_characters.models import UserCharacter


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
