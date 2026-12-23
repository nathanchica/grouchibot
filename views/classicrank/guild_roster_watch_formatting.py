from collections.abc import Sequence
from datetime import datetime
from typing import Final

import discord

from data.classicrank.validators import (
    normalize_classicrank_guild_name,
    normalize_classicrank_guild_name_key,
)
from services.classicrank.guild_roster_watch_types import DepartedGuildMember
from utils.constants import UNICODE_BULLET, UNICODE_ELLIPSIS
from utils.text import escape_discord_text, format_bounded_discord_text, normalize_single_line
from utils.validation import is_strict_int
from views.classicrank.formatting import format_classicrank_source_footer

GUILD_ROSTER_WATCH_EMBED_TITLE: Final[str] = "Guild Roster Update"
GUILD_ROSTER_WATCH_DEPARTURES_INTRO: Final[str] = "The following players have left:"
GUILD_ROSTER_WATCH_MISSING_GUILDS_HEADING: Final[str] = "**Guilds Not Found on ClassicRank**"
GUILD_ROSTER_WATCH_MAX_DESCRIPTION_LENGTH: Final[int] = 4096

_DISCORD_USER_PROFILE_URL_PREFIX: Final[str] = "https://discord.com/users/"
_MAX_MASKED_LINK_LABEL_LENGTH: Final[int] = 100


def _sanitize_plain_text(*, text: str) -> str:
    """Normalizes single-line text and escapes Discord markdown and mentions."""
    normalized = normalize_single_line(text=text)
    raw = normalized if normalized is not None else text.strip()
    return escape_discord_text(text=raw)


def _sanitize_link_label(*, display_name: str | None, user_id: int) -> str:
    """Normalizes, bounds, and bracket-escapes a masked Discord user profile link label."""
    normalized = normalize_single_line(text=display_name) if display_name is not None else None
    raw = normalized if normalized is not None else f"User {user_id}"
    return format_bounded_discord_text(
        text=raw,
        max_length=_MAX_MASKED_LINK_LABEL_LENGTH,
        escape_brackets=True,
    )


def _format_missing_guilds_intro(*, count: int) -> str:
    """Builds singular or plural explanation copy for watched guilds returning 404 on ClassicRank."""
    if count == 1:
        return (
            "The following watched guild could not be found on ClassicRank "
            "(it may have been renamed, disbanded, or become empty). "
            "You can remove it with `@grouchibot config guildrosterwatch edit` (or `guildwatch edit`)."
        )
    return (
        "The following watched guilds could not be found on ClassicRank "
        "(they may have been renamed, disbanded, or become empty). "
        "You can remove them with `@grouchibot config guildrosterwatch edit` (or `guildwatch edit`)."
    )


def _sort_and_dedupe_missing_guild_names(*, missing_guild_names: Sequence[str]) -> list[str]:
    """Normalizes, case-insensitively deduplicates, and alphabetically sorts missing guild names."""
    if isinstance(missing_guild_names, str | bytes):
        raise ValueError("missing_guild_names must be a sequence of guild names")
    seen_keys: set[str] = set()
    cleaned: list[str] = []
    for raw_name in missing_guild_names:
        normalized = normalize_classicrank_guild_name(name=raw_name)
        if normalized is None:
            continue
        key = normalize_classicrank_guild_name_key(name=normalized)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        cleaned.append(normalized)
    cleaned.sort(key=lambda name: (name.casefold(), name))
    return cleaned


def _bound_line_length(*, line: str, max_length: int) -> str:
    """Truncates an oversized single line cleanly without leaving a dangling escape backslash."""
    if len(line) <= max_length:
        return line
    if max_length == 1:
        return UNICODE_ELLIPSIS
    prefix = line[: max_length - 1]
    # Drop an odd trailing backslash so the ellipsis does not get escaped or break markdown.
    trailing_backslashes = len(prefix) - len(prefix.rstrip("\\"))
    if trailing_backslashes % 2 == 1:
        prefix = prefix[:-1]
    return f"{prefix}{UNICODE_ELLIPSIS}"


def _format_bounded_departed_member_line(*, entry: DepartedGuildMember, max_length: int) -> str:
    """Formats a departed member line within `max_length`, preserving registered user links when possible."""
    safe_char_name = _sanitize_plain_text(text=entry.character_name)
    safe_guild_name = _sanitize_plain_text(text=entry.guild_name)
    plain_line = f"{safe_char_name} ({safe_guild_name})"
    if entry.user_id is None:
        return _bound_line_length(line=plain_line, max_length=max_length)

    safe_label = _sanitize_link_label(display_name=entry.user_display_name, user_id=entry.user_id)
    profile_url = f"{_DISCORD_USER_PROFILE_URL_PREFIX}{entry.user_id}"
    link_suffix = f" {UNICODE_BULLET} [{safe_label}]({profile_url})"
    full_line = f"{plain_line}{link_suffix}"
    if len(full_line) <= max_length:
        return full_line

    # When registered, shrink the character/guild prefix first so the masked [label](url) link stays intact.
    prefix_budget = max_length - len(link_suffix)
    if prefix_budget >= 1:
        bounded_prefix = _bound_line_length(line=plain_line, max_length=prefix_budget)
        return f"{bounded_prefix}{link_suffix}"

    # Omit the profile link when the suffix alone cannot fit so we never emit truncated Markdown.
    return _bound_line_length(line=plain_line, max_length=max_length)


def _pack_section_pages(
    *,
    header: str,
    lines: Sequence[str],
    body_budget: int,
    existing_pages: list[str],
) -> None:
    """Packs a titled section of lines into `existing_pages`, repeating `header` on split pages."""
    if not lines:
        return

    # Reserve room for the section header, a newline, and at least one character of line text.
    available_for_line = body_budget - len(header) - 1
    if available_for_line <= 0:
        raise ValueError("max_description_length is too small to fit section header and attribution footer")

    safe_lines = [_bound_line_length(line=line, max_length=available_for_line) for line in lines]

    # Combine the missing-guilds notice onto the final departure page when the entire section fits cleanly.
    if existing_pages:
        full_block = f"{header}\n" + "\n".join(safe_lines)
        if len(existing_pages[-1]) + 2 + len(full_block) <= body_budget:
            existing_pages[-1] = f"{existing_pages[-1]}\n\n{full_block}"
            return

    current_page = header
    for line in safe_lines:
        candidate = f"{current_page}\n{line}"
        if len(candidate) <= body_budget:
            current_page = candidate
        else:
            existing_pages.append(current_page)
            current_page = f"{header}\n{line}"
    existing_pages.append(current_page)


def format_departed_member_line(*, entry: DepartedGuildMember) -> str:
    """Formats one departed character line, omitting the user link suffix when unregistered."""
    safe_char_name = _sanitize_plain_text(text=entry.character_name)
    safe_guild_name = _sanitize_plain_text(text=entry.guild_name)
    if entry.user_id is None:
        return f"{safe_char_name} ({safe_guild_name})"

    safe_label = _sanitize_link_label(display_name=entry.user_display_name, user_id=entry.user_id)
    profile_url = f"{_DISCORD_USER_PROFILE_URL_PREFIX}{entry.user_id}"
    return f"{safe_char_name} ({safe_guild_name}) {UNICODE_BULLET} [{safe_label}]({profile_url})"


def build_guild_roster_watch_embeds(
    *,
    departures: Sequence[DepartedGuildMember],
    missing_guild_names: Sequence[str],
    embed_color: int,
    source_timestamp: datetime,
    max_description_length: int = GUILD_ROSTER_WATCH_MAX_DESCRIPTION_LENGTH,
) -> tuple[discord.Embed, ...]:
    """Builds themed, paginated announcement embeds combining departures and 404 guild notices."""
    if not is_strict_int(max_description_length) or not (
        1 <= max_description_length <= GUILD_ROSTER_WATCH_MAX_DESCRIPTION_LENGTH
    ):
        raise ValueError(f"max_description_length must be between 1 and {GUILD_ROSTER_WATCH_MAX_DESCRIPTION_LENGTH}")

    deduped_missing = _sort_and_dedupe_missing_guild_names(missing_guild_names=missing_guild_names)
    if not departures and not deduped_missing:
        return ()

    # Sort deterministically by guild name then character name (case-insensitive) across all watched guilds.
    sorted_departures = sorted(
        departures,
        key=lambda entry: (
            entry.guild_name.casefold(),
            entry.character_name.casefold(),
            entry.guild_name,
            entry.character_name,
        ),
    )

    source_footer = format_classicrank_source_footer(timestamp=source_timestamp)
    footer_suffix = f"\n\n{source_footer}"
    body_budget = max_description_length - len(footer_suffix)
    if body_budget <= 0:
        raise ValueError("max_description_length is too small to fit ClassicRank attribution footer")

    pages: list[str] = []
    if sorted_departures:
        departure_line_budget = body_budget - len(GUILD_ROSTER_WATCH_DEPARTURES_INTRO) - 1
        if departure_line_budget <= 0:
            raise ValueError("max_description_length is too small to fit section header and attribution footer")
        departure_lines = [
            _format_bounded_departed_member_line(entry=entry, max_length=departure_line_budget)
            for entry in sorted_departures
        ]
        _pack_section_pages(
            header=GUILD_ROSTER_WATCH_DEPARTURES_INTRO,
            lines=departure_lines,
            body_budget=body_budget,
            existing_pages=pages,
        )

    if deduped_missing:
        missing_header = (
            f"{GUILD_ROSTER_WATCH_MISSING_GUILDS_HEADING}\n{_format_missing_guilds_intro(count=len(deduped_missing))}"
        )
        missing_lines = [f"- {_sanitize_plain_text(text=name)}" for name in deduped_missing]
        _pack_section_pages(
            header=missing_header,
            lines=missing_lines,
            body_budget=body_budget,
            existing_pages=pages,
        )

    total_pages = len(pages)
    embeds: list[discord.Embed] = []
    for page_index, body in enumerate(pages):
        embed = discord.Embed(
            title=GUILD_ROSTER_WATCH_EMBED_TITLE,
            description=f"{body}{footer_suffix}",
            color=embed_color,
        )
        if total_pages > 1:
            embed.set_footer(text=f"Page {page_index + 1}/{total_pages}")
        embeds.append(embed)
    return tuple(embeds)
