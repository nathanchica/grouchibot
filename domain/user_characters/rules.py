"""Pure normalization and validation rules for user character names."""

from domain.user_characters.constants import (
    USER_CHARACTER_NAME_MAX_LENGTH,
    USER_CHARACTER_NORMALIZED_NAME_MAX_LENGTH,
)
from domain.user_characters.errors import UserCharactersError
from utils.text import normalize_nfc_name, normalize_nfc_name_key


def normalize_character_name(*, name: str) -> str | None:
    """Strips unsafe chars, collapses whitespace, and NFC-normalizes a character name."""
    return normalize_nfc_name(name=name)


def normalize_character_name_key(*, name: str) -> str:
    """Computes the case-insensitive NFC-normalized lookup key for a character name."""
    return normalize_nfc_name_key(name=name)


def require_character_name(*, raw_name: object, action: str | None = None) -> str:
    """Validates and normalizes a character name into a single-line NFC string (1-25 chars)."""
    # Treat None as the user omitting the name argument; other non-string values are caller bugs.
    if raw_name is None:
        raise UserCharactersError.name_missing(action=action, max_length=USER_CHARACTER_NAME_MAX_LENGTH)
    if not isinstance(raw_name, str):
        raise TypeError("name must be a string")

    normalized = normalize_character_name(name=raw_name)
    if normalized is None:
        raise UserCharactersError.name_missing(action=action, max_length=USER_CHARACTER_NAME_MAX_LENGTH)

    if (
        len(normalized) > USER_CHARACTER_NAME_MAX_LENGTH
        or len(normalize_character_name_key(name=normalized)) > USER_CHARACTER_NORMALIZED_NAME_MAX_LENGTH
    ):
        raise UserCharactersError.name_too_long(
            name=normalized,
            action=action,
            max_length=USER_CHARACTER_NAME_MAX_LENGTH,
        )

    return normalized
