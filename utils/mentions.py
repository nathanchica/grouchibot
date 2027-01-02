"""Pure regex parsers for Discord user mention syntax (`<@id>`, `<@!id>`, and raw snowflakes)."""

import re
from dataclasses import dataclass
from typing import Final, Literal

_USER_MENTION_OR_ID_RE: Final[re.Pattern[str]] = re.compile(r"^(?:<@!?([0-9]{15,22})>|([0-9]{15,22}))$")
_USER_MENTION_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"<@!?([0-9]{15,22})>")
_ROLE_MENTION_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"<@&[0-9]{15,22}>")
_MASS_MENTION_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"@(?:everyone|here)\b", re.IGNORECASE)
_MENTION_SEPARATOR_RE: Final[re.Pattern[str]] = re.compile(r"\s*(?:,\s*)?")

UserMentionErrorReason = Literal[
    "missing",
    "role",
    "mass_mention",
    "multiple",
    "too_many",
    "invalid_trailing",
]


class UserMentionParseError(ValueError):
    """Raised when extracting explicit `<@id>` / `<@!id>` user mentions from text fails."""

    def __init__(
        self,
        *,
        reason: UserMentionErrorReason,
        max_targets: int | None = None,
    ) -> None:
        self.reason: UserMentionErrorReason = reason
        self.max_targets = max_targets
        super().__init__(f"Invalid user mention input ({reason})")


@dataclass(frozen=True, slots=True)
class ExtractedUserMentions:
    """Extracted deduplicated Discord user IDs and any unconsumed trailing text."""

    user_ids: tuple[int, ...]
    trailing_text: str = ""


def _raise_if_role_or_mass_mention(*, text: str, pos: int) -> None:
    if _ROLE_MENTION_PREFIX_RE.match(text, pos) is not None:
        raise UserMentionParseError(reason="role")
    if _MASS_MENTION_PREFIX_RE.match(text, pos) is not None:
        raise UserMentionParseError(reason="mass_mention")


def extract_user_id(*, token: str) -> int | None:
    """Extracts a numeric Discord user ID from a raw snowflake ID or `<@id>` / `<@!id>` mention token."""
    match = _USER_MENTION_OR_ID_RE.fullmatch(token.strip())
    if match is None:
        return None
    raw_id = match.group(1) or match.group(2)
    return int(raw_id)


def extract_leading_user_mention_id(*, text: str | None) -> int | None:
    """Returns the Discord user ID when `text` starts with a `<@id>` / `<@!id>` mention, else None."""
    if not text:
        return None
    match = _USER_MENTION_PREFIX_RE.match(text.lstrip())
    if match is None:
        return None
    return int(match.group(1))


def extract_user_mentions(
    *,
    text: str | None,
    max_targets: int | None = None,
    allow_trailing: bool = False,
) -> ExtractedUserMentions:
    """Extracts 1+ explicit `<@id>` / `<@!id>` user mentions from `text`.

    When `allow_trailing` is False, any trailing text or separator not followed by
    another mention raises `UserMentionParseError(reason="invalid_trailing")`.
    When `allow_trailing` is True, extracts leading mentions and returns the rest in
    `trailing_text`. When `max_targets == 1`, duplicate mentions such as `<@1> <@1>`
    are rejected with `reason="multiple"`; otherwise IDs are deduplicated before
    enforcing `max_targets`.
    """
    if max_targets is not None and max_targets <= 0:
        raise ValueError("max_targets must be positive")

    source = (text or "").lstrip() if allow_trailing else (text or "").strip()
    if not source:
        raise UserMentionParseError(reason="missing")

    raw_ids: list[int] = []
    pos = 0
    while pos < len(source):
        mention_match = _USER_MENTION_PREFIX_RE.match(source, pos)
        if mention_match is None:
            if not raw_ids:
                _raise_if_role_or_mass_mention(text=source, pos=pos)
                raise UserMentionParseError(reason="missing")
            break

        raw_ids.append(int(mention_match.group(1)))
        pos = mention_match.end()

        sep_match = _MENTION_SEPARATOR_RE.match(source, pos)
        after_sep = sep_match.end() if sep_match is not None else pos

        if after_sep >= len(source):
            if after_sep > pos and not allow_trailing:
                raise UserMentionParseError(reason="invalid_trailing")
            pos = after_sep
            break

        if _USER_MENTION_PREFIX_RE.match(source, after_sep) is not None:
            if max_targets == 1:
                raise UserMentionParseError(reason="multiple", max_targets=1)
            pos = after_sep
            continue

        _raise_if_role_or_mass_mention(text=source, pos=after_sep)
        if not allow_trailing:
            raise UserMentionParseError(reason="invalid_trailing")
        pos = after_sep
        break

    deduped_ids = tuple(dict.fromkeys(raw_ids))
    if max_targets is not None and len(deduped_ids) > max_targets:
        raise UserMentionParseError(reason="too_many", max_targets=max_targets)

    return ExtractedUserMentions(user_ids=deduped_ids, trailing_text=source[pos:])
