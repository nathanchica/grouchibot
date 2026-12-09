from __future__ import annotations

import re
from typing import TYPE_CHECKING

import emoji

if TYPE_CHECKING:
    import discord

_CUSTOM_EMOJI_TAG_RE = re.compile(r"^<a?:[A-Za-z0-9_]+:(?P<id>[0-9]+)>$")


def is_single_unicode_emoji(value: str) -> bool:
    """Returns True when value represents a single standard Unicode emoji sequence."""
    if not value or "\ufe0f\ufe0f" in value or "\ufe0e" in value:
        return False
    if emoji.is_emoji(value):
        candidate = value
    elif len(value) >= 2 and value.endswith("\ufe0f") and value[-2] not in ("\ufe0f", "\ufe0e", "\u20e3"):
        # Accept a single trailing VS16 (\ufe0f) appended by some OS pickers to default-emoji glyphs (e.g. ⭐️).
        candidate = value[:-1]
    else:
        return False
    meta = emoji.EMOJI_DATA.get(candidate)
    return meta is not None and meta.get("status") != emoji.STATUS["component"]


def emoji_comparison_key(value: str) -> str:
    """Normalizes variation selectors so visually identical Unicode emojis compare equal."""
    return value.replace("\ufe0f", "").replace("\ufe0e", "")


def normalize_emoji(value: object, *, field_name: str = "emoji") -> str:
    """Validates and normalizes a custom emoji ID, `<a?:name:id>` tag, or standard Unicode emoji."""
    if isinstance(value, bool) or not isinstance(value, str | int):
        raise ValueError(f"{field_name} must be a valid emoji string or custom emoji ID")

    if isinstance(value, int):
        if value < 0:
            raise ValueError(f"{field_name} must be a non-negative custom emoji ID")
        return str(value)

    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field_name} must be a non-empty emoji or custom emoji ID")

    if normalized.isascii() and normalized.isdigit():
        return normalized

    tag_match = _CUSTOM_EMOJI_TAG_RE.match(normalized)
    if tag_match is not None:
        return tag_match.group("id")

    if is_single_unicode_emoji(normalized):
        return normalized

    raise ValueError(f"{field_name} must be a standard Unicode emoji, custom emoji ID, or <:name:id> tag")


def normalize_optional_emoji(value: object, *, field_name: str = "emoji") -> str | None:
    """Validates and normalizes an optional emoji, returning None if unset."""
    if value is None:
        return None
    return normalize_emoji(value, field_name=field_name)


def extract_reaction_emoji(*, payload: discord.RawReactionActionEvent) -> str | None:
    """Extracts a custom emoji ID string or standard Unicode emoji from a reaction payload."""
    reaction_emoji = getattr(payload, "emoji", None)
    if reaction_emoji is None:
        return None
    if isinstance(reaction_emoji, str):
        stripped = reaction_emoji.strip()
        return stripped or None
    emoji_id = getattr(reaction_emoji, "id", None)
    if emoji_id is not None:
        return str(emoji_id)
    emoji_name = getattr(reaction_emoji, "name", None)
    if isinstance(emoji_name, str):
        stripped = emoji_name.strip()
        return stripped or None
    return None
