"""Pure normalization and URL-path safety guards for ClassicRank names and metadata."""

import re
import unicodedata
from typing import Final

from domain.classicrank.constants import (
    CLASSICRANK_CHARACTER_NAME_MAX_LENGTH,
    CLASSICRANK_CHARACTER_NORMALIZED_NAME_MAX_LENGTH,
    CLASSICRANK_GUILD_NAME_MAX_LENGTH,
    CLASSICRANK_GUILD_NORMALIZED_NAME_MAX_LENGTH,
    CLASSICRANK_TEXT_FIELD_MAX_LENGTH,
    CLASSICRANK_WORLD_MAX_LENGTH,
    CLASSICRANK_WORLD_PATTERN,
)
from domain.classicrank.errors import ClassicRankError
from utils.text import normalize_nfc_name, normalize_nfc_name_key, normalize_single_line

_WORLD_REGEX: Final[re.Pattern[str]] = re.compile(CLASSICRANK_WORLD_PATTERN)
_UNSAFE_UNICODE_CATEGORIES: Final[frozenset[str]] = frozenset({"Cc", "Cf", "Cs"})
_FORBIDDEN_NAME_CHARS: Final[frozenset[str]] = frozenset({"/", "\\", "?", "#", ",", "%"})
_FORBIDDEN_GUILD_PATH_CHARS: Final[frozenset[str]] = frozenset({"/", "\\", "?", "#", "%"})


class ClassicRankGuildPathNameError(ValueError):
    """Raised when a canonical guild name is not valid for URL-path lookups."""

    reason: str
    name: str | None

    def __init__(self, *, reason: str, name: str | None = None) -> None:
        self.reason = reason
        self.name = name
        super().__init__(f"invalid classicrank guild name: {reason}")


def normalize_classicrank_world(*, world: str) -> str:
    """Validates and normalizes a ClassicRank world identifier."""
    normalized = world.strip().lower()
    if not normalized or len(normalized) > CLASSICRANK_WORLD_MAX_LENGTH or _WORLD_REGEX.fullmatch(normalized) is None:
        raise ValueError(
            f"world must match {CLASSICRANK_WORLD_PATTERN} and be at most {CLASSICRANK_WORLD_MAX_LENGTH} characters"
        )
    return normalized


def normalize_classicrank_character_name(*, name: str) -> str | None:
    """Strips unsafe chars, collapses whitespace, and NFC-normalizes a character name."""
    return normalize_nfc_name(name=name)


def normalize_classicrank_character_name_key(*, name: str) -> str:
    """Computes the case-insensitive NFC-normalized lookup key for a character name."""
    return normalize_nfc_name_key(name=name)


def normalize_bounded_classicrank_name(*, name: str) -> str | None:
    """Normalizes a character name and returns `None` if empty or exceeding ClassicRank length bounds."""
    normalized = normalize_classicrank_character_name(name=name)
    if (
        normalized is None
        or len(normalized) > CLASSICRANK_CHARACTER_NAME_MAX_LENGTH
        or len(normalize_classicrank_character_name_key(name=normalized))
        > CLASSICRANK_CHARACTER_NORMALIZED_NAME_MAX_LENGTH
    ):
        return None
    return normalized


def normalize_classicrank_guild_name(*, name: str) -> str | None:
    """Strips unsafe chars, collapses whitespace, and NFC-normalizes a guild name."""
    return normalize_nfc_name(name=name)


def normalize_classicrank_guild_name_key(*, name: str) -> str:
    """Computes the case-insensitive NFC-normalized lookup key for a guild name."""
    return normalize_nfc_name_key(name=name)


def normalize_bounded_classicrank_guild_name(*, name: str) -> str | None:
    """Normalizes a guild name and returns `None` if empty or exceeding ClassicRank guild length bounds."""
    normalized = normalize_classicrank_guild_name(name=name)
    if (
        normalized is None
        or len(normalized) > CLASSICRANK_GUILD_NAME_MAX_LENGTH
        or len(normalize_classicrank_guild_name_key(name=normalized)) > CLASSICRANK_GUILD_NORMALIZED_NAME_MAX_LENGTH
    ):
        return None
    return normalized


def normalize_classicrank_text(
    *,
    text: str,
    max_length: int = CLASSICRANK_TEXT_FIELD_MAX_LENGTH,
) -> str | None:
    """Normalizes single-line ClassicRank text metadata, returning `None` if empty or over `max_length`."""
    normalized = normalize_single_line(text=text)
    if normalized is None or len(normalized) > max_length:
        return None
    return normalized


def normalize_classicrank_guild_path_name(*, raw_name: object) -> str:
    """Validates and NFC-normalizes a canonical guild name safe for ClassicRank URL-path lookups."""
    if not isinstance(raw_name, str):
        raise ClassicRankGuildPathNameError(reason="not_a_string")

    stripped = raw_name.strip()
    if not stripped:
        raise ClassicRankGuildPathNameError(reason="empty")

    # Block control, format (including ZWJ), and surrogate chars before checking spaces and path safety.
    if any(unicodedata.category(ch) in _UNSAFE_UNICODE_CATEGORIES for ch in stripped):
        raise ClassicRankGuildPathNameError(reason="unsafe_chars")

    # Allow regular ASCII spaces inside canonical guild names, but block tabs/newlines/exotic spaces.
    if any(ch != " " and ch.isspace() for ch in stripped):
        raise ClassicRankGuildPathNameError(name=stripped, reason="whitespace")

    if any(ch in _FORBIDDEN_GUILD_PATH_CHARS for ch in stripped) or stripped in {".", ".."}:
        raise ClassicRankGuildPathNameError(name=stripped, reason="invalid_chars")

    # Collapse consecutive ASCII spaces and NFC-normalize to match DB guild name normalization.
    normalized = normalize_single_line(text=stripped)
    if normalized is None:
        raise ClassicRankGuildPathNameError(name=stripped, reason="empty")
    normalized = unicodedata.normalize("NFC", normalized)

    if (
        len(normalized) > CLASSICRANK_GUILD_NAME_MAX_LENGTH
        or len(normalize_classicrank_guild_name_key(name=normalized)) > CLASSICRANK_GUILD_NORMALIZED_NAME_MAX_LENGTH
    ):
        raise ClassicRankGuildPathNameError(name=normalized, reason="too_long")

    return normalized


def normalize_classicrank_lookup_name(*, raw_name: object) -> str:
    """Validates and NFC-normalizes a character name for ClassicRank lookups."""
    if not isinstance(raw_name, str):
        raise ClassicRankError.invalid_name(reason="not_a_string")

    stripped = raw_name.strip()
    if not stripped:
        raise ClassicRankError.invalid_name(reason="empty")

    if any(unicodedata.category(ch) in _UNSAFE_UNICODE_CATEGORIES for ch in stripped):
        raise ClassicRankError.invalid_name(reason="unsafe_chars")

    if any(ch.isspace() for ch in stripped):
        raise ClassicRankError.invalid_name(name=stripped, reason="whitespace")

    if any(ch in _FORBIDDEN_NAME_CHARS for ch in stripped) or stripped in {".", ".."}:
        raise ClassicRankError.invalid_name(name=stripped, reason="invalid_chars")

    normalized = unicodedata.normalize("NFC", stripped)
    if len(normalized) > CLASSICRANK_CHARACTER_NAME_MAX_LENGTH:
        raise ClassicRankError.invalid_name(name=normalized, reason="too_long")

    return normalized


def normalize_classicrank_guild_lookup_name(*, raw_name: object) -> str:
    """Validates and NFC-normalizes a guild name for ClassicRank path and search lookups."""
    try:
        return normalize_classicrank_guild_path_name(raw_name=raw_name)
    except ClassicRankGuildPathNameError as err:
        raise ClassicRankError.invalid_name(name=err.name, reason=err.reason) from err
