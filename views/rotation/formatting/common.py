from collections.abc import Sequence
from typing import Final, assert_never

from data.party.constants import PartyAccess
from data.rotation.constants import (
    DEFAULT_ROTATION_MEMBERS_PAGE_SIZE,
    DEFAULT_ROTATION_PAGE_SIZE,
    MAX_TEAM_SLOTS,
    RotationStatus,
)
from data.server_config.constants import DEFAULT_EMBED_COLOR
from views.common import format_pagination_footer
from views.party.formatting import format_party_title

ROTATION_EMBED_COLOR: Final[int] = DEFAULT_EMBED_COLOR.hex_value
ROTATION_VIEW_TIMEOUT_SECONDS: Final[float] = 300.0
ROTATION_DELETE_TIMEOUT_SECONDS: Final[float] = 60.0
ROTATION_MODAL_TIMEOUT_SECONDS: Final[float] = 300.0
ROTATION_PAGE_SIZE: Final[int] = DEFAULT_ROTATION_PAGE_SIZE
ROTATION_MEMBERS_PAGE_SIZE: Final[int] = DEFAULT_ROTATION_MEMBERS_PAGE_SIZE
MAX_ROTATION_INLINE_SLOTS: Final[int] = MAX_TEAM_SLOTS
MAX_LAYOUT_VIEW_TEXT_CHARS: Final[int] = 4000
MAX_DISCORD_ALLOWED_USER_MENTIONS: Final[int] = 100
MAX_SKIPPED_SEED_WARNINGS_CHARS: Final[int] = 1000
MAX_COMPACT_START_MENTIONS_CHARS: Final[int] = 1500

ROTATION_NO_LONGER_EXISTS_ERROR: Final[str] = "This rotation no longer exists."
LEADERLESS_ROTATION_NOTICE: Final[str] = "This rotation currently has no leaders."
ROTATION_BECAME_LEADERLESS_NOTICE: Final[str] = (
    "This rotation now has no leaders. Server admins retain full management permissions and can promote a new leader."
)


def format_rotation_status_label(*, status: RotationStatus) -> str:
    """Returns the human-readable status badge (`Running` or `Stopped`) for a rotation."""
    match status:
        case RotationStatus.RUNNING:
            return "Running"
        case RotationStatus.STOPPED:
            return "Stopped"
        case _:
            assert_never(status)


def format_rotation_access_label(*, access: PartyAccess) -> str:
    """Returns the human-readable access mode label (`Public` or `Invite-only`)."""
    match access:
        case PartyAccess.PUBLIC:
            return "Public"
        case PartyAccess.PRIVATE:
            return "Invite-only"
        case _:
            assert_never(access)


def format_rotation_title(*, alias: str, name: str) -> str:
    """Formats the shared `## [alias] Name` heading for rotation cards."""
    return format_party_title(alias=alias, name=name)


def format_rotation_slot_duration(*, seconds: int) -> str:
    """Formats a positive slot duration in seconds concisely (e.g. `2h`, `1h 30m`, `45s`)."""
    if isinstance(seconds, bool) or not isinstance(seconds, int) or seconds <= 0:
        raise ValueError("seconds must be a positive integer")
    if seconds < 60:
        return f"{seconds}s"
    total_minutes = seconds // 60
    hours, minutes = divmod(total_minutes, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    return " ".join(parts)


def format_rotation_pagination_footer(
    *,
    page: int,
    total_pages: int,
    total_count: int,
    singular: str,
    plural: str,
) -> str:
    """Formats the compact `-# Page X of Y` footer line for paginated rotation LayoutViews."""
    return format_pagination_footer(
        page=page,
        total_pages=total_pages,
        total_count=total_count,
        singular=singular,
        plural=plural,
    )


def pluralize(*, count: int, singular: str, plural: str | None = None) -> str:
    """Returns `singular` when `count == 1`, otherwise `plural` or `<singular>s`."""
    if count == 1:
        return singular
    return plural if plural is not None else f"{singular}s"


def sum_section_chars(*, sections: Sequence[str | None]) -> int:
    """Sums the character lengths of all non-None sections."""
    return sum(len(part) for part in sections if part is not None)


def truncate_section_to_budget(*, text: str, max_chars: int) -> str:
    """Truncates a fallback section at a line or character boundary to honor the 4,000-char limit."""
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    suffix = "\n-# ..."
    if max_chars <= len(suffix):
        return "…" if max_chars >= 1 else ""
    cutoff = max_chars - len(suffix)
    newline_pos = text.rfind("\n", 0, cutoff)
    if newline_pos > 0:
        return f"{text[:newline_pos]}{suffix}"
    return f"{text[:cutoff]}{suffix}"
