from collections.abc import Sequence
from typing import Final, assert_never

from data.party.constants import PartyAccess
from data.rotation.constants import (
    DEFAULT_ROTATION_MEMBERS_PAGE_SIZE,
    DEFAULT_ROTATION_PAGE_SIZE,
    MAX_TEAM_SLOTS,
    ROTATION_SLOT_NAME_MAX_LENGTH,
    ROTATION_TEAM_NAME_MAX_LENGTH,
    RotationStatus,
)
from data.server_config.constants import DEFAULT_EMBED_COLOR
from utils.text import escape_discord_text, format_bounded_discord_text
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


def format_rotation_card_heading(
    *,
    title: str,
    alias: str,
    name: str,
    status: RotationStatus | None = None,
) -> str:
    """Formats `## <Title> - [alias] Name` with an optional trailing status badge."""
    escaped_alias = escape_discord_text(text=alias, escape_brackets=True)
    escaped_name = escape_discord_text(text=name, escape_brackets=True)
    status_suffix = f" `{format_rotation_status_label(status=status)}`" if status is not None else ""
    return f"## {title} - [{escaped_alias}] {escaped_name}{status_suffix}"


def format_rotation_slot_label(
    *,
    slot_name: str,
    team_name: str | None = None,
    max_team_len: int = ROTATION_TEAM_NAME_MAX_LENGTH,
    max_slot_len: int = ROTATION_SLOT_NAME_MAX_LENGTH,
) -> str:
    """Formats `**Slot**` or `**[Team] Slot**` with bounded, escaped Discord markdown."""
    escaped_slot = format_bounded_discord_text(
        text=slot_name,
        max_length=max_slot_len,
        escape_brackets=True,
    )
    if team_name is not None:
        escaped_team = format_bounded_discord_text(
            text=team_name,
            max_length=max_team_len,
            escape_brackets=True,
        )
        return f"**[{escaped_team}] {escaped_slot}**"
    return f"**{escaped_slot}**"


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


def format_bounded_bullet_section(
    *,
    heading: str,
    lines: Sequence[str],
    max_chars: int | None,
    item_singular: str,
    item_plural: str | None = None,
) -> str | None:
    """Packs `heading` + bullet `lines` within `max_chars`, appending a count tail or compact fallback."""
    if not lines:
        return None
    if max_chars is not None and max_chars <= 0:
        return None

    if max_chars is None:
        return f"{heading}\n" + "\n".join(lines)

    # Greedily pack as many lines as fit while reserving space for a `(+N more ...)` tail if any remain.
    total = len(lines)
    included: list[str] = []
    used_chars = len(heading)
    for idx, line in enumerate(lines):
        remaining_after = total - (idx + 1)
        if remaining_after > 0:
            tail_noun = pluralize(count=remaining_after, singular=item_singular, plural=item_plural)
            tail = f"\n-# (+{remaining_after} more {tail_noun})"
        else:
            tail = ""
        if used_chars + 1 + len(line) + len(tail) <= max_chars:
            included.append(line)
            used_chars += 1 + len(line)
        else:
            break

    if included:
        remaining = total - len(included)
        if remaining > 0:
            tail_noun = pluralize(count=remaining, singular=item_singular, plural=item_plural)
            return f"{heading}\n" + "\n".join(included) + f"\n-# (+{remaining} more {tail_noun})"
        return f"{heading}\n" + "\n".join(included)

    # Fallback when even a single bullet line cannot fit inside max_chars.
    total_noun = pluralize(count=total, singular=item_singular, plural=item_plural)
    compact_notice = f"{heading}\n-# {total} {total_noun} omitted due to length."
    if len(compact_notice) <= max_chars:
        return compact_notice
    short_tail = f"-# (+{total} {total_noun})"
    if len(short_tail) <= max_chars:
        return short_tail
    return None
