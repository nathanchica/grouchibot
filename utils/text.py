import re
import unicodedata
from collections.abc import Sequence
from typing import Final, Literal

_UNSAFE_URL_CATEGORIES: Final[frozenset[str]] = frozenset({"Cc", "Cf", "Cs"})
_URL_OR_INVITE_RE = re.compile(
    r"(?:\b[a-z][a-z0-9+.-]*://\S+|\bwww\.\S+|\b(?:discord\.gg|discord(?:app)?\.com/invite)/\S+)",
    re.IGNORECASE,
)

UserMessageErrorCode = Literal["too_long", "contains_url_or_invite"]


class InvalidUserMessageError(ValueError):
    """Raised when a user-supplied message exceeds length limits or contains blocked links."""

    def __init__(self, *, reason: UserMessageErrorCode, max_length: int) -> None:
        self.reason = reason
        self.max_length = max_length
        super().__init__(f"Invalid user message ({reason})")


def strip_unsafe_chars(*, text: str) -> str:
    """Removes control characters (except standard whitespace) and Unicode Cf format characters except ZWJ (U+200D)."""
    cleaned_chars: list[str] = []
    for ch in text:
        category = unicodedata.category(ch)
        # Preserve U+200D (ZWJ) so composite emojis stay intact; normalize_single_line rejects standalone Cf text.
        if category == "Cf" and ch != "\u200d":
            continue
        if category == "Cc" and not ch.isspace():
            continue
        cleaned_chars.append(ch)
    return "".join(cleaned_chars)


def has_visible_chars(*, text: str) -> bool:
    """Returns True if text contains at least one visible non-format, non-mark character."""
    return any(unicodedata.category(ch)[0] not in {"C", "Z", "M"} for ch in text)


def normalize_single_line(*, text: str) -> str | None:
    """Strips unsafe characters and collapses all whitespace/newlines into single spaces.

    Returns None when no visible non-format characters remain.
    """
    cleaned = strip_unsafe_chars(text=text)
    collapsed = " ".join(cleaned.split())
    if not collapsed or not has_visible_chars(text=collapsed):
        return None
    return collapsed


def clean_multiline(*, text: str) -> str:
    """Strips unsafe characters and normalizes CRLF/CR line endings to LF without trimming."""
    return strip_unsafe_chars(text=text).replace("\r\n", "\n").replace("\r", "\n")


def normalize_multiline(*, text: str) -> str | None:
    """Strips unsafe characters and outer whitespace while preserving internal line breaks.

    Returns None when no visible non-format characters remain.
    """
    cleaned = clean_multiline(text=text).strip()
    if not cleaned or not has_visible_chars(text=cleaned):
        return None
    return cleaned


def normalize_nfc_name(*, name: str) -> str | None:
    """Strips unsafe chars, collapses whitespace, and NFC-normalizes a name."""
    normalized = normalize_single_line(text=name)
    if normalized is None:
        return None
    return unicodedata.normalize("NFC", normalized)


def normalize_nfc_name_key(*, name: str) -> str:
    """Computes the case-insensitive NFC-normalized lookup key for a name."""
    return unicodedata.normalize("NFC", name.casefold())


def normalize_http_url(*, url: str, max_length: int) -> str | None:
    """Validates and strips an `http(s)` URL within length limits, returning `None` if invalid."""
    stripped = url.strip()
    if not stripped or len(stripped) > max_length or not stripped.startswith(("https://", "http://")):
        return None
    if any(ch.isspace() or unicodedata.category(ch) in _UNSAFE_URL_CATEGORIES for ch in stripped):
        return None
    return stripped


def contains_url_or_invite(*, text: str) -> bool:
    """Returns True if the text contains a URL or Discord server invite."""
    return bool(_URL_OR_INVITE_RE.search(text))


def normalize_user_message(
    *,
    message: str | None,
    max_length: int,
) -> str | None:
    """Validates and normalizes an optional user-supplied message.

    Returns the normalized single-line string, or None when `message` is None or
    contains no visible characters. Raises `InvalidUserMessageError` when the
    normalized message exceeds `max_length` or contains a URL/invite.
    """
    if message is None:
        return None

    normalized = normalize_single_line(text=message)
    if normalized is None:
        return None

    if len(normalized) > max_length:
        raise InvalidUserMessageError(reason="too_long", max_length=max_length)

    if contains_url_or_invite(text=normalized):
        raise InvalidUserMessageError(reason="contains_url_or_invite", max_length=max_length)

    return normalized


def format_english_list(*, items: Sequence[str]) -> str:
    """Formats one or more items into a natural English list."""
    if not items:
        raise ValueError("items must contain at least one item")
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return f"{', '.join(items[:-1])}, and {items[-1]}"
