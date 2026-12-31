import re
import unicodedata
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Literal

import discord

DEFAULT_CODE_PREVIEW_LENGTH = 48
UserMessageErrorCode = Literal["too_long", "contains_url_or_invite"]


class InvalidUserMessageError(ValueError):
    """Raised when a user-supplied message exceeds length limits or contains blocked links."""

    def __init__(self, *, reason: UserMessageErrorCode, max_length: int) -> None:
        self.reason = reason
        self.max_length = max_length
        super().__init__(f"Invalid user message ({reason})")


_CUSTOM_EMOJI_RE = re.compile(r"(<a?:[a-zA-Z0-9_]{2,32}:[0-9]{17,20}>)")
_ROLE_MENTION_RE = re.compile(r"<@&([0-9]+)>")
_USER_MENTION_RE = re.compile(r"<@!?([0-9]{15,22})>")
_MASS_MENTION_RE = re.compile(r"@(everyone|here)", re.IGNORECASE)
_NON_UNDERSCORE_WORD_RE = re.compile(r"[^\W_]")
_MARKDOWN_ESCAPE_RE = re.compile(
    r"([_\\~*`]|^>(?:>>)?\s|\[(?=(?:[^\[\]\n]++|\[[^\[\]\n]*+\])++\]\([^)\n]+\))|^#{1,3}|^\s*-)",
    re.MULTILINE,
)
_LINK_LABEL_ESCAPE_RE = re.compile(r"([\\_*~`[\]])")
_CONSECUTIVE_PIPE_RE = re.compile(r"\|(?=\|)")
_URL_OR_INVITE_RE = re.compile(
    r"(?:\b[a-z][a-z0-9+.-]*://\S+|\bwww\.\S+|\b(?:discord\.gg|discord(?:app)?\.com/invite)/\S+)",
    re.IGNORECASE,
)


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


def escape_discord_mentions(
    *,
    text: str,
    include_user_mentions: bool = True,
) -> str:
    """Neutralizes Discord mass/role (and optionally user) mentions with zero-width spaces."""
    escaped = _ROLE_MENTION_RE.sub("<@\u200b&\\1>", text)
    if include_user_mentions:
        escaped = _USER_MENTION_RE.sub(lambda match: f"<@\u200b{match.group(0)[2:]}", escaped)
        escaped = discord.utils.escape_mentions(escaped)
    return _MASS_MENTION_RE.sub("@\u200b\\1", escaped)


def _is_intraword_underscore(*, text: str, index: int) -> bool:
    """Returns True when `text[index]` is a single `_` flanked by non-underscore word characters."""
    if index <= 0 or index + 1 >= len(text):
        return False
    # Combining marks immediately after `_` attach to `_` itself rather than forming a following word character.
    if _NON_UNDERSCORE_WORD_RE.match(text[index + 1]) is None:
        return False
    # Walk back past Unicode combining marks (category M*) attached to the preceding base character.
    prev_index = index - 1
    while prev_index >= 0 and unicodedata.category(text[prev_index])[0] == "M":
        prev_index -= 1
    return prev_index >= 0 and _NON_UNDERSCORE_WORD_RE.match(text[prev_index]) is not None


def _escape_markdown_match(match: re.Match[str]) -> str:
    """Escapes a matched markdown token, leaving single intraword underscores unescaped."""
    token = match.group(1)
    # Discord renders \_ literally inside masked links and does not trigger emphasis on single intraword underscores.
    if token == "_" and _is_intraword_underscore(text=match.string, index=match.start()):
        return "_"
    return f"\\{token}"


def escape_discord_text(*, text: str, escape_brackets: bool = False) -> str:
    """Escapes Discord markdown and mentions while preserving valid custom emojis.

    Single `|` characters and single intraword `_` characters (such as `Alice_Smith`)
    are left unescaped (preventing literal backslashes inside `[label](url)` links), while
    consecutive pipes (`||+`) are broken with zero-width spaces and boundary or repeated
    underscores (`_foo_`, `__foo__`) are escaped. When `escape_brackets` is True, also
    escapes standalone `[` and `]` so text is safe inside `[label](url)` links.
    """
    parts = _CUSTOM_EMOJI_RE.split(text)
    escaped_parts: list[str] = []
    for index, part in enumerate(parts):
        if index % 2 == 1:
            escaped_parts.append(part)
        else:
            markdown_re = _LINK_LABEL_ESCAPE_RE if escape_brackets else _MARKDOWN_ESCAPE_RE
            escaped_md = markdown_re.sub(_escape_markdown_match, part)
            escaped_pipes = _CONSECUTIVE_PIPE_RE.sub("|\u200b", escaped_md)
            escaped_parts.append(escape_discord_mentions(text=escaped_pipes))
    return "".join(escaped_parts)


def format_bounded_discord_text(
    *,
    text: str,
    max_length: int,
    escape_brackets: bool = True,
) -> str:
    """Normalizes single-line text, escapes Discord markdown, and bounds post-escaped length."""
    if max_length <= 0:
        return ""
    normalized = normalize_single_line(text=text)
    raw = normalized if normalized is not None else text.strip()
    if not raw:
        return ""

    # Fast path: keep normal text untouched when escaping does not exceed the budget.
    escaped = escape_discord_text(text=raw, escape_brackets=escape_brackets)
    if len(escaped) <= max_length:
        return escaped

    if max_length == 1:
        return "…"

    # Binary search the longest prefix whose escaped string plus ellipsis fits inside max_length.
    low = 0
    high = len(raw) - 1
    best = "…"
    while low <= high:
        mid = (low + high) // 2
        candidate = f"{raw[:mid]}…" if mid > 0 else "…"
        escaped_candidate = escape_discord_text(text=candidate, escape_brackets=escape_brackets)
        if len(escaped_candidate) <= max_length:
            best = escaped_candidate
            low = mid + 1
        else:
            high = mid - 1
    return best


def format_code_preview(*, text: str, max_length: int = DEFAULT_CODE_PREVIEW_LENGTH) -> str:
    """Normalizes, truncates, and sanitizes text for safe display inside Discord inline code spans.

    Examples:
        `'@everyone   foo'` -> `'@\\u200beveryone foo'`
        `"bad`input"` -> `"bad'input"`
        `'missing_user'` -> `'missing_user'`
        `'a' * 60` -> `f"{'a' * 48}..."`
    """
    if max_length <= 0:
        raise ValueError("max_length must be positive")
    cleaned = " ".join(strip_unsafe_chars(text=text).split()).replace("`", "'")
    truncated = f"{cleaned[:max_length]}..." if len(cleaned) > max_length else cleaned
    return escape_discord_mentions(text=truncated)


def format_english_list(*, items: Sequence[str]) -> str:
    """Formats one or more items into a natural English list."""
    if not items:
        raise ValueError("items must contain at least one item")
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return f"{', '.join(items[:-1])}, and {items[-1]}"


def format_discord_timestamp(*, timestamp: datetime, style: str = "F") -> str:
    """Formats a datetime as a Discord localized timestamp tag (default `<t:epoch:F>`)."""
    utc_dt = timestamp.replace(tzinfo=UTC) if timestamp.tzinfo is None else timestamp.astimezone(UTC)
    return f"<t:{int(utc_dt.timestamp())}:{style}>"
