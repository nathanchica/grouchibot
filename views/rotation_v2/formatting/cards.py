"""Formatting helpers for rotation v2 overview, roster, list, and availability cards."""

import math
from collections.abc import Mapping, Sequence
from datetime import timedelta

import discord

from data.rotation_v2.constants import (
    ROTATION_SLOT_NAME_MAX_LENGTH,
    ROTATION_TEAM_NAME_MAX_LENGTH,
    RotationAccess,
    RotationBlockState,
    RotationStatus,
)
from data.rotation_v2.types import (
    RotationListEntry,
    RotationListPage,
    RotationSlotSummary,
    RotationSummary,
    RotationTeamSummary,
)
from services.availability.types import AVAILABILITY_FIND_LOOKAHEAD_DAYS
from services.rotation_v2.queries import (
    RotationAvailabilityResult,
    RotationAvailableMemberEntry,
    RotationRosterEntry,
    RotationRosterPageResult,
)
from utils.discord_text import escape_discord_text, format_bounded_discord_text, format_discord_timestamp
from utils.validation import require_positive_int
from views.formatting import (
    MAX_USER_DISPLAY_NAME_LENGTH,
    format_user_display_name,
    format_user_profile_link,
)
from views.roster import (
    CharacterRosterEntry,
    format_character_roster_entries,
    format_character_roster_row,
)
from views.rotation_v2.formatting.common import (
    LEADERLESS_ROTATION_NOTICE,
    MAX_LAYOUT_VIEW_TEXT_CHARS,
    MAX_ROTATION_INLINE_SLOTS,
    format_rotation_access_label,
    format_rotation_block_duration,
    format_rotation_status_label,
    format_rotation_title,
    pluralize,
    sum_section_chars,
    truncate_section_to_budget,
)


def _format_slot_holder(
    *,
    user_id: int,
    display_names: Mapping[str, str] | None = None,
    link_user: bool = True,
    max_user_name_length: int = MAX_USER_DISPLAY_NAME_LENGTH,
) -> str:
    """Formats a slot holder as a clickable profile link or compact escaped name."""
    display_name = (display_names or {}).get(str(user_id))
    if link_user:
        return format_user_profile_link(
            user_id=user_id,
            display_name=display_name,
            max_length=max_user_name_length,
        )
    return format_user_display_name(
        user_id=user_id,
        display_name=display_name,
        max_length=max_user_name_length,
    )


def _format_remaining_duration(
    *,
    remaining: timedelta,
    extends_beyond_lookahead: bool,
    lookahead_days: int,
) -> str:
    """Formats an available member's remaining window compactly (e.g. `2h 30m`, `7d+`)."""
    if extends_beyond_lookahead:
        return f"{lookahead_days}d+"
    total_minutes = max(0, int(remaining.total_seconds() // 60))
    if total_minutes == 0:
        return "<1m"
    days, rem_minutes = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(rem_minutes, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    return " ".join(parts)


def _format_available_character_details(*, entry: RotationAvailableMemberEntry) -> str | None:
    """Formats optional primary character name and level for availability list rows."""
    if entry.character_name is None and entry.character_level is None:
        return None
    if entry.character_name is not None and entry.character_level is not None:
        escaped = escape_discord_text(text=entry.character_name, escape_brackets=True)
        return f"{escaped} Lv. {entry.character_level}"
    if entry.character_name is not None:
        return escape_discord_text(text=entry.character_name, escape_brackets=True)
    return f"Lv. {entry.character_level}"


def format_rotation_info_header(
    *,
    summary: RotationSummary,
    guild: discord.Guild | None = None,
    known_role_id: int | None = None,
) -> str:
    """Formats the title, optional role pill, roster count, and description for a rotation info card."""
    rotation = summary.rotation
    status_label = format_rotation_status_label(status=rotation.status)
    access_suffix = (
        f" *({format_rotation_access_label(access=rotation.access)})*"
        if rotation.access is RotationAccess.PRIVATE
        else ""
    )

    # Confirm the Discord role still exists in the guild before rendering an @role pill.
    show_role = False
    if rotation.role_id is not None:
        if known_role_id is not None and rotation.role_id == known_role_id:
            show_role = True
        else:
            get_role = getattr(guild, "get_role", None) if guild is not None else None
            show_role = get_role(rotation.role_id) is not None if callable(get_role) else True

    role_prefix = f"<@&{rotation.role_id}> • " if show_role and rotation.role_id is not None else ""
    member_noun = pluralize(count=summary.member_count, singular="member")
    title = format_rotation_title(alias=rotation.alias, name=rotation.name)

    lines: list[str] = [
        f"{title} `{status_label}`",
        f"-# {role_prefix}{summary.member_count} {member_noun}{access_suffix}",
    ]
    if rotation.description:
        escaped_desc = escape_discord_text(text=rotation.description, escape_brackets=True)
        lines.append(f"\n{escaped_desc}")
    return "\n".join(lines)


def format_rotation_info_channel(*, channel_id: int | None) -> str | None:
    """Formats the bound channel section for a rotation info card, or `None` when unset."""
    if channel_id is None:
        return None
    return f"### Channel\n<#{channel_id}>"


def format_rotation_info_leaders(
    *,
    leader_ids: Sequence[int],
    display_names: Mapping[str, str] | None = None,
    compact: bool = False,
    max_name_length: int = MAX_USER_DISPLAY_NAME_LENGTH,
) -> str:
    """Formats the leaders section for a rotation info card."""
    if not leader_ids:
        return f"### Leaders\n{LEADERLESS_ROTATION_NOTICE}"
    if compact:
        names = [
            format_user_display_name(
                user_id=leader_id,
                display_name=(display_names or {}).get(str(leader_id)),
                max_length=max_name_length,
            )
            for leader_id in leader_ids
        ]
        return "### Leaders\n" + ", ".join(names)

    rows = [
        (
            f"• {
                format_user_profile_link(
                    user_id=leader_id,
                    display_name=(display_names or {}).get(str(leader_id)),
                    max_length=max_name_length,
                )
            }"
        )
        for leader_id in leader_ids
    ]
    return "### Leaders\n" + "\n".join(rows)


def format_rotation_slot_state(
    *,
    slot: RotationSlotSummary,
    status: RotationStatus,
    display_names: Mapping[str, str] | None = None,
    link_user: bool = True,
    max_user_name_length: int = MAX_USER_DISPLAY_NAME_LENGTH,
) -> str:
    """Formats one slot's current running or seeded state plus optional priority count badge."""
    if status is RotationStatus.RUNNING:
        if slot.active_user_id is not None:
            holder = _format_slot_holder(
                user_id=slot.active_user_id,
                display_names=display_names,
                link_user=link_user,
                max_user_name_length=max_user_name_length,
            )
            is_seeking = slot.active_state is RotationBlockState.NEEDS_COVER
            state_text = f"{holder} [Needs Cover]" if is_seeking else holder
        else:
            state_text = "OPEN"
    elif slot.seeded_user_id is not None:
        holder = _format_slot_holder(
            user_id=slot.seeded_user_id,
            display_names=display_names,
            link_user=link_user,
            max_user_name_length=max_user_name_length,
        )
        if slot.seeded_block_count is not None and slot.seeded_block_count > 0:
            duration_label = format_rotation_block_duration(block_count=slot.seeded_block_count)
            state_text = f"Assigned: {holder} ({duration_label})"
        else:
            state_text = f"Assigned: {holder}"
    else:
        state_text = "OPEN"

    if slot.priority_count > 0:
        return f"{state_text} • {slot.priority_count} priority"
    return state_text


def format_rotation_team_status_summary(
    *,
    team: RotationTeamSummary,
    status: RotationStatus,
) -> str:
    """Formats a compact per-team slot count summary (`X/Y active` or `X slots, Y assigned`)."""
    if status is RotationStatus.RUNNING:
        return f"{team.active_slot_count}/{team.slot_count} active"
    slot_noun = pluralize(count=team.slot_count, singular="slot")
    assigned_suffix = f", {team.seeded_slot_count} assigned" if team.seeded_slot_count > 0 else ""
    return f"{team.slot_count} {slot_noun}{assigned_suffix}"


def format_rotation_info_teams(
    *,
    summary: RotationSummary,
    display_names: Mapping[str, str] | None = None,
    max_team_name_length: int = ROTATION_TEAM_NAME_MAX_LENGTH,
    max_slot_name_length: int = ROTATION_SLOT_NAME_MAX_LENGTH,
    link_slot_users: bool = True,
    max_user_name_length: int = MAX_USER_DISPLAY_NAME_LENGTH,
) -> str:
    """Formats teams inline (`<= 25` slots) or as compact summaries (`> 25` slots)."""
    if not summary.teams:
        return "### Teams\n*No teams configured yet.*"

    ordered_teams = sorted(summary.teams, key=lambda item: item.sort_order)
    rows: list[str] = []

    if summary.slot_count <= MAX_ROTATION_INLINE_SLOTS:
        for team in ordered_teams:
            escaped_team = format_bounded_discord_text(
                text=team.name,
                max_length=max_team_name_length,
            )
            slot_noun = pluralize(count=team.slot_count, singular="slot")
            rows.append(f"• **{escaped_team}** ({team.slot_count} {slot_noun})")
            if team.slot_count == 0:
                rows.append("  • *No slots configured yet.*")
            elif team.slots:
                for slot in sorted(team.slots, key=lambda item: item.sort_order):
                    escaped_slot = format_bounded_discord_text(
                        text=slot.name,
                        max_length=max_slot_name_length,
                    )
                    state_text = format_rotation_slot_state(
                        slot=slot,
                        status=summary.rotation.status,
                        display_names=display_names,
                        link_user=link_slot_users,
                        max_user_name_length=max_user_name_length,
                    )
                    rows.append(f"  • **{escaped_slot}** - {state_text}")
        return "### Teams\n" + "\n".join(rows)

    for team in ordered_teams:
        escaped_team = format_bounded_discord_text(
            text=team.name,
            max_length=max_team_name_length,
        )
        summary_text = format_rotation_team_status_summary(team=team, status=summary.rotation.status)
        rows.append(f"• **{escaped_team}** - {summary_text}")

    rows.append("-# Select a team below to view its slots.")
    return "### Teams\n" + "\n".join(rows)


def format_rotation_team_inspector(
    *,
    team: RotationTeamSummary,
    slots: Sequence[RotationSlotSummary],
    status: RotationStatus,
    display_names: Mapping[str, str] | None = None,
    max_team_name_length: int = ROTATION_TEAM_NAME_MAX_LENGTH,
    max_slot_name_length: int = ROTATION_SLOT_NAME_MAX_LENGTH,
    link_slot_users: bool = True,
    max_user_name_length: int = MAX_USER_DISPLAY_NAME_LENGTH,
) -> str:
    """Formats the single-team slot inspector body showing all configured slots inline."""
    escaped_team = format_bounded_discord_text(
        text=team.name,
        max_length=max_team_name_length,
    )
    slot_count = len(slots)
    slot_noun = pluralize(count=slot_count, singular="slot")
    header = f"### {escaped_team} ({slot_count} {slot_noun})"
    if not slots:
        return f"{header}\n*No slots configured yet.*"

    rows = [
        (
            f"• **{format_bounded_discord_text(text=slot.name, max_length=max_slot_name_length)}** - "
            f"{
                format_rotation_slot_state(
                    slot=slot,
                    status=status,
                    display_names=display_names,
                    link_user=link_slot_users,
                    max_user_name_length=max_user_name_length,
                )
            }"
        )
        for slot in sorted(slots, key=lambda item: item.sort_order)
    ]
    return f"{header}\n" + "\n".join(rows)


def build_rotation_info_sections(
    *,
    summary: RotationSummary,
    display_names: Mapping[str, str] | None = None,
    guild: discord.Guild | None = None,
    known_role_id: int | None = None,
) -> tuple[str, str | None, str, str]:
    """Builds `(header, channel, leaders, teams)` sections guaranteed strictly under 4,000 characters."""
    header_text = format_rotation_info_header(
        summary=summary,
        guild=guild,
        known_role_id=known_role_id,
    )
    channel_text = format_rotation_info_channel(channel_id=summary.rotation.channel_id)

    # Step 1: Try full profile links and full bounded names.
    leaders_text = format_rotation_info_leaders(
        leader_ids=summary.leader_ids,
        display_names=display_names,
    )
    teams_text = format_rotation_info_teams(
        summary=summary,
        display_names=display_names,
    )
    if sum_section_chars(sections=(header_text, channel_text, leaders_text, teams_text)) < MAX_LAYOUT_VIEW_TEXT_CHARS:
        return header_text, channel_text, leaders_text, teams_text

    # Step 2: Compact leaders to plain escaped names so teams keep full detail.
    leaders_text = format_rotation_info_leaders(
        leader_ids=summary.leader_ids,
        display_names=display_names,
        compact=True,
    )
    if sum_section_chars(sections=(header_text, channel_text, leaders_text, teams_text)) < MAX_LAYOUT_VIEW_TEXT_CHARS:
        return header_text, channel_text, leaders_text, teams_text

    # Step 3: Drop profile link URLs from inline slot holders and progressively tighten caps.
    cap_steps: tuple[tuple[int, int, int], ...] = (
        (ROTATION_TEAM_NAME_MAX_LENGTH, ROTATION_SLOT_NAME_MAX_LENGTH, MAX_USER_DISPLAY_NAME_LENGTH),
        (36, 24, 14),
        (28, 20, 12),
        (22, 16, 10),
        (16, 12, 8),
        (12, 10, 8),
        (8, 8, 6),
    )
    for team_cap, slot_cap, user_cap in cap_steps:
        teams_text = format_rotation_info_teams(
            summary=summary,
            display_names=display_names,
            max_team_name_length=team_cap,
            max_slot_name_length=slot_cap,
            link_slot_users=False,
            max_user_name_length=user_cap,
        )
        if (
            sum_section_chars(sections=(header_text, channel_text, leaders_text, teams_text))
            < MAX_LAYOUT_VIEW_TEXT_CHARS
        ):
            return header_text, channel_text, leaders_text, teams_text

    # Step 4: Final safety clamp to stay strictly below Discord's 4,000-character limit.
    fixed_chars = sum_section_chars(sections=(header_text, channel_text, leaders_text))
    remaining_for_teams = max(0, MAX_LAYOUT_VIEW_TEXT_CHARS - 1 - fixed_chars)
    return (
        header_text,
        channel_text,
        leaders_text,
        truncate_section_to_budget(text=teams_text, max_chars=remaining_for_teams),
    )


def build_rotation_team_inspector_sections(
    *,
    summary: RotationSummary,
    team: RotationTeamSummary,
    slots: Sequence[RotationSlotSummary],
    display_names: Mapping[str, str] | None = None,
    guild: discord.Guild | None = None,
    known_role_id: int | None = None,
) -> tuple[str, str]:
    """Builds `(header, team_inspector)` sections guaranteed strictly under 4,000 characters."""
    header_text = format_rotation_info_header(
        summary=summary,
        guild=guild,
        known_role_id=known_role_id,
    )

    team_text = format_rotation_team_inspector(
        team=team,
        slots=slots,
        status=summary.rotation.status,
        display_names=display_names,
    )
    if sum_section_chars(sections=(header_text, team_text)) < MAX_LAYOUT_VIEW_TEXT_CHARS:
        return header_text, team_text

    cap_steps: tuple[tuple[int, int, int], ...] = (
        (ROTATION_TEAM_NAME_MAX_LENGTH, ROTATION_SLOT_NAME_MAX_LENGTH, MAX_USER_DISPLAY_NAME_LENGTH),
        (36, 24, 14),
        (24, 18, 12),
        (16, 12, 8),
        (10, 8, 6),
    )
    for team_cap, slot_cap, user_cap in cap_steps:
        team_text = format_rotation_team_inspector(
            team=team,
            slots=slots,
            status=summary.rotation.status,
            display_names=display_names,
            max_team_name_length=team_cap,
            max_slot_name_length=slot_cap,
            link_slot_users=False,
            max_user_name_length=user_cap,
        )
        if sum_section_chars(sections=(header_text, team_text)) < MAX_LAYOUT_VIEW_TEXT_CHARS:
            return header_text, team_text

    remaining_for_team = max(0, MAX_LAYOUT_VIEW_TEXT_CHARS - 1 - len(header_text))
    return header_text, truncate_section_to_budget(text=team_text, max_chars=remaining_for_team)


def build_rotation_roster_entries(
    *,
    entries: Sequence[RotationRosterEntry],
    display_names: Mapping[str, str] | None = None,
) -> list[CharacterRosterEntry]:
    """Converts `RotationRosterEntry` rows into `CharacterRosterEntry` rows for roster rendering."""
    names = display_names or {}
    return [
        CharacterRosterEntry(
            user_id=entry.user_id,
            display_name=names.get(str(entry.user_id), f"User {entry.user_id}"),
            character_name=entry.primary_character_name,
            character_level=entry.primary_character_level,
            badge="Leader" if entry.is_leader else None,
        )
        for entry in entries
    ]


def format_rotation_roster_entry(
    *,
    entry: RotationRosterEntry,
    index: int = 1,
    index_width: int | None = None,
) -> str:
    """Formats one code-numbered roster row with character details and optional leader tag."""
    return format_character_roster_row(
        user_id=entry.user_id,
        character_name=entry.primary_character_name,
        character_level=entry.primary_character_level,
        badge="Leader" if entry.is_leader else None,
        index=index,
        index_width=index_width,
    )


def format_rotation_members_roster(
    *,
    page_result: RotationRosterPageResult,
    display_names: Mapping[str, str] | None = None,
    roster_entries: Sequence[CharacterRosterEntry] | None = None,
) -> str:
    """Formats a paginated roster section from a `RotationRosterPageResult`."""
    resolved_entries = (
        roster_entries
        if roster_entries is not None
        else (
            build_rotation_roster_entries(entries=page_result.entries, display_names=display_names)
            if page_result.total_count > 0 and page_result.entries
            else ()
        )
    )
    start_index = max(0, page_result.page) * max(1, page_result.page_size) + 1
    return format_character_roster_entries(
        entries=resolved_entries,
        empty_text="*No roster members in this rotation.*",
        heading="### Roster",
        start_index=start_index,
    )


def format_rotation_list_row(*, entry: RotationListEntry) -> str:
    """Formats one compact rotation summary row for a paginated server list."""
    escaped_alias = escape_discord_text(text=entry.alias, escape_brackets=True)
    escaped_name = escape_discord_text(text=entry.name, escape_brackets=True)
    access_tag = " *(Private)*" if entry.access is RotationAccess.PRIVATE else ""
    status_label = format_rotation_status_label(status=entry.status)
    team_noun = pluralize(count=entry.team_count, singular="team")
    member_noun = pluralize(count=entry.member_count, singular="member")
    return (
        f"• [{escaped_alias}] **{escaped_name}**{access_tag} `{status_label}` • "
        f"<#{entry.channel_id}> • {entry.team_count} {team_noun} • {entry.member_count} {member_noun}"
    )


def format_rotation_list_body(*, list_page: RotationListPage) -> str:
    """Formats the body of a paginated rotation list card."""
    if list_page.total_count <= 0 or not list_page.entries:
        return "No rotations in this server yet."
    return "\n".join(format_rotation_list_row(entry=entry) for entry in list_page.entries)


def format_rotation_availability_header(*, result: RotationAvailabilityResult) -> str:
    """Formats the `[alias] Name` heading and queried timestamp for rotation availability results."""
    title = format_rotation_title(alias=result.rotation.alias, name=result.rotation.name)
    if result.is_now:
        subtitle = f"-# Available now • {format_discord_timestamp(timestamp=result.target_utc, style='F')}"
    else:
        full_ts = format_discord_timestamp(timestamp=result.target_utc, style="F")
        rel_ts = format_discord_timestamp(timestamp=result.target_utc, style="R")
        subtitle = f"-# Available at {full_ts} ({rel_ts})"
    return f"{title}\n{subtitle}"


def format_rotation_availability_entry(
    *,
    index: int,
    entry: RotationAvailableMemberEntry,
    display_names: Mapping[str, str] | None = None,
    lookahead_days: int = AVAILABILITY_FIND_LOOKAHEAD_DAYS,
) -> str:
    """Formats one available roster member row with optional character name/level and remaining window."""
    idx = require_positive_int(value=index, name="index")
    profile_link = format_user_profile_link(
        user_id=entry.user_id,
        display_name=(display_names or {}).get(str(entry.user_id)),
        max_length=MAX_USER_DISPLAY_NAME_LENGTH,
    )
    details = _format_available_character_details(entry=entry)
    line1 = f"**{idx}.** {profile_link} ({details})" if details is not None else f"**{idx}.** {profile_link}"
    remaining_label = _format_remaining_duration(
        remaining=entry.remaining,
        extends_beyond_lookahead=entry.extends_beyond_lookahead,
        lookahead_days=lookahead_days,
    )
    return f"{line1}\n-# for {remaining_label}"


def format_rotation_availability_body(
    *,
    result: RotationAvailabilityResult,
    display_names: Mapping[str, str] | None = None,
    page: int = 0,
    page_size: int = 10,
) -> str:
    """Formats the paginated body of a rotation availability query."""
    size = require_positive_int(value=page_size, name="page_size")
    if not result.entries:
        if result.total_member_count == 0:
            return "No active members in this rotation."
        if result.is_now:
            return "No members of this rotation are available right now."
        return "No members of this rotation are available at that time."

    total_pages = max(1, math.ceil(len(result.entries) / size))
    clamped_page = max(0, min(page, total_pages - 1))
    start = clamped_page * size
    page_entries = result.entries[start : start + size]
    return "\n".join(
        format_rotation_availability_entry(
            index=start + offset + 1,
            entry=entry,
            display_names=display_names,
            lookahead_days=result.lookahead_days,
        )
        for offset, entry in enumerate(page_entries)
    )
