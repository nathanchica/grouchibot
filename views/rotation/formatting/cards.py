from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import discord

from data.party.constants import PartyAccess
from data.rotation.constants import (
    ROTATION_SLOT_NAME_MAX_LENGTH,
    ROTATION_TEAM_NAME_MAX_LENGTH,
    RotationCheckinStatus,
    RotationStatus,
)
from data.rotation.models import Rotation
from data.rotation.types import (
    RotationListEntry,
    RotationListPage,
    RotationMembersPage,
    RotationSlotSummary,
    RotationSummary,
    RotationTeamSummary,
)
from services.rotation.types import (
    InitialSlotAssignment,
    RotationRosterMemberEntry,
    StartRotationOutcome,
    StopRotationOutcome,
)
from utils.text import escape_discord_text, format_bounded_discord_text, format_discord_timestamp
from views.common import (
    MAX_USER_DISPLAY_NAME_LENGTH,
    format_user_display_name,
    format_user_profile_link,
)
from views.roster import (
    CharacterRosterEntry,
    format_character_roster_entries,
    format_character_roster_row,
)
from views.rotation.formatting.common import (
    LEADERLESS_ROTATION_NOTICE,
    MAX_COMPACT_START_MENTIONS_CHARS,
    MAX_DISCORD_ALLOWED_USER_MENTIONS,
    MAX_LAYOUT_VIEW_TEXT_CHARS,
    MAX_ROTATION_INLINE_SLOTS,
    format_rotation_access_label,
    format_rotation_slot_duration,
    format_rotation_status_label,
    format_rotation_title,
)
from views.rotation.formatting.notices import format_rotation_skipped_seed_warnings


@dataclass(frozen=True, slots=True)
class RotationStartedSections:
    """Pre-budgeted TextDisplay sections and pingable user IDs for the public start card."""

    header_text: str
    assignments_text: str
    warnings_text: str | None
    mention_user_ids: tuple[int, ...]


def format_rotation_info_header(
    *,
    summary: RotationSummary,
    guild: discord.Guild | None = None,
    known_role_id: int | None = None,
) -> str:
    """Formats the title, optional role + roster metadata, and optional description for `RotationInfoView`."""
    status_label = format_rotation_status_label(status=summary.status)
    access_suffix = (
        f" *({format_rotation_access_label(access=summary.access)})*" if summary.access == PartyAccess.PRIVATE else ""
    )

    # Check if the Discord role still exists in the guild before rendering an @role pill.
    show_role = False
    if summary.role_id is not None:
        if known_role_id is not None and summary.role_id == known_role_id:
            show_role = True
        else:
            get_role = getattr(guild, "get_role", None) if guild is not None else None
            show_role = get_role(summary.role_id) is not None if callable(get_role) else True

    role_prefix = f"<@&{summary.role_id}> • " if show_role and summary.role_id is not None else ""
    member_count = summary.member_count
    member_noun = "member" if member_count == 1 else "members"
    title = format_rotation_title(alias=summary.alias, name=summary.name)

    lines: list[str] = [
        f"{title} `{status_label}`",
        f"-# {role_prefix}{member_count} {member_noun}{access_suffix}",
    ]
    if summary.description:
        escaped_desc = escape_discord_text(text=summary.description, escape_brackets=True)
        lines.append(f"\n{escaped_desc}")
    return "\n".join(lines)


def format_rotation_info_channel(*, channel_id: int | None) -> str | None:
    """Formats the bound channel section for `RotationInfoView`, or `None` when unset."""
    if channel_id is None:
        return None
    # Always render `<#id>` directly so uncached private or archived threads still resolve for authorized users.
    return f"### Channel\n<#{channel_id}>"


def format_rotation_info_leaders(
    *,
    leader_ids: Sequence[int],
    display_names: Mapping[str, str] | None = None,
    compact: bool = False,
    max_name_length: int = MAX_USER_DISPLAY_NAME_LENGTH,
) -> str:
    """Formats the leaders section for `RotationInfoView`."""
    if not leader_ids:
        return f"### Leaders\n{LEADERLESS_ROTATION_NOTICE}"
    if compact:
        # Compact fallback omits Discord user-link URLs to free character budget on large cards.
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
        f"• {
            format_user_profile_link(
                user_id=leader_id,
                display_name=(display_names or {}).get(str(leader_id)),
                max_length=max_name_length,
            )
        }"
        for leader_id in leader_ids
    ]
    return "### Leaders\n" + "\n".join(rows)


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
            is_seeking = slot.active_checkin_status is RotationCheckinStatus.SEEKING_FILL
            state_text = f"{holder} [Needs Cover]" if is_seeking else holder
        else:
            state_text = "OPEN"
    else:
        if slot.seeded_user_id is not None:
            holder = _format_slot_holder(
                user_id=slot.seeded_user_id,
                display_names=display_names,
                link_user=link_user,
                max_user_name_length=max_user_name_length,
            )
            if slot.seeded_duration_seconds is not None and slot.seeded_duration_seconds > 0:
                duration_label = format_rotation_slot_duration(seconds=slot.seeded_duration_seconds)
                state_text = f"Seeded: {holder} ({duration_label})"
            else:
                state_text = f"Seeded: {holder}"
        else:
            state_text = "OPEN"

    if slot.priority_count > 0:
        return f"{state_text} • {slot.priority_count} priority"
    return state_text


def format_rotation_info_teams(
    *,
    summary: RotationSummary,
    display_names: Mapping[str, str] | None = None,
    max_team_name_length: int = ROTATION_TEAM_NAME_MAX_LENGTH,
    max_slot_name_length: int = ROTATION_SLOT_NAME_MAX_LENGTH,
    link_slot_users: bool = True,
    max_user_name_length: int = MAX_USER_DISPLAY_NAME_LENGTH,
) -> str:
    """Formats the teams section inline (`<= 25` slots) or as compact summaries (`> 25` slots)."""
    if not summary.teams:
        return "### Teams\n*No teams configured yet.*"

    ordered_teams = sorted(summary.teams, key=lambda item: item.sort_order)
    rows: list[str] = []

    if summary.slot_count <= MAX_ROTATION_INLINE_SLOTS:
        # Inline Slot Mode: list each team and its configured slots in deterministic sort_order.
        for team in ordered_teams:
            escaped_team = format_bounded_discord_text(
                text=team.name,
                max_length=max_team_name_length,
            )
            slot_noun = "slot" if team.slot_count == 1 else "slots"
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
                        status=summary.status,
                        display_names=display_names,
                        link_user=link_slot_users,
                        max_user_name_length=max_user_name_length,
                    )
                    rows.append(f"  • **{escaped_slot}** - {state_text}")
        return "### Teams\n" + "\n".join(rows)

    # Compact Summary Mode: show one summary line per team and point the caller to the Team selector.
    for team in ordered_teams:
        escaped_team = format_bounded_discord_text(
            text=team.name,
            max_length=max_team_name_length,
        )
        if summary.status is RotationStatus.RUNNING:
            rows.append(f"• **{escaped_team}** - {team.active_slot_count}/{team.slot_count} active")
        else:
            slot_noun = "slot" if team.slot_count == 1 else "slots"
            seeded_suffix = f", {team.seeded_slot_count} seeded" if team.seeded_slot_count > 0 else ""
            rows.append(f"• **{escaped_team}** - {team.slot_count} {slot_noun}{seeded_suffix}")

    rows.append("-# Select a team below to inspect individual team slots.")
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
    """Formats the single-team slot inspector body showing all configured slots in full inline detail."""
    escaped_team = format_bounded_discord_text(
        text=team.name,
        max_length=max_team_name_length,
    )
    slot_count = len(slots)
    slot_noun = "slot" if slot_count == 1 else "slots"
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


def _sum_section_chars(*, sections: Sequence[str | None]) -> int:
    return sum(len(part) for part in sections if part is not None)


def _truncate_section_to_budget(*, text: str, max_chars: int) -> str:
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


def _group_initial_assignments_by_team(
    *,
    assignments: Sequence[InitialSlotAssignment],
) -> list[tuple[str, list[InitialSlotAssignment]]]:
    """Groups initial slot assignments by team in deterministic `(team_sort_order, slot_sort_order)` order."""
    ordered = sorted(
        assignments,
        key=lambda item: (item.team_sort_order, item.team_id, item.slot_sort_order, item.slot_id),
    )
    groups: dict[UUID, tuple[str, list[InitialSlotAssignment]]] = {}
    for assignment in ordered:
        if assignment.team_id not in groups:
            groups[assignment.team_id] = (assignment.team_name, [])
        groups[assignment.team_id][1].append(assignment)
    return list(groups.values())


def _format_inline_initial_slot(
    *,
    assignment: InitialSlotAssignment,
    max_slot_name_length: int,
) -> str:
    """Formats one slot line for inline initial-start rendering (`<= 25` slots)."""
    escaped_slot = format_bounded_discord_text(
        text=assignment.slot_name,
        max_length=max_slot_name_length,
        escape_brackets=True,
    )
    if assignment.user_id is None:
        return f"• **{escaped_slot}** - OPEN"

    if assignment.is_imminent:
        if assignment.start_utc is not None and assignment.end_utc is not None:
            start_rel = format_discord_timestamp(timestamp=assignment.start_utc, style="R")
            end_time = format_discord_timestamp(timestamp=assignment.end_utc, style="t")
            return f"• **{escaped_slot}** - <@{assignment.user_id}> (starts {start_rel}, until {end_time})"
        if assignment.start_utc is not None:
            start_rel = format_discord_timestamp(timestamp=assignment.start_utc, style="R")
            return f"• **{escaped_slot}** - <@{assignment.user_id}> (starts {start_rel})"
        if assignment.end_utc is not None:
            end_time = format_discord_timestamp(timestamp=assignment.end_utc, style="t")
            return f"• **{escaped_slot}** - <@{assignment.user_id}> (until {end_time})"
        return f"• **{escaped_slot}** - <@{assignment.user_id}> (starting soon)"

    seeded_suffix = " (seeded)" if assignment.was_seeded else ""
    if assignment.end_utc is not None:
        end_time = format_discord_timestamp(timestamp=assignment.end_utc, style="t")
        return f"• **{escaped_slot}** - <@{assignment.user_id}> (until {end_time}){seeded_suffix}"
    return f"• **{escaped_slot}** - <@{assignment.user_id}>{seeded_suffix}"


def _format_bounded_initial_holders(
    *,
    mention_user_ids: Sequence[int],
    max_chars: int | None,
    max_mentions: int = MAX_DISCORD_ALLOWED_USER_MENTIONS,
) -> tuple[str, tuple[int, ...]]:
    """Formats the compact `Initial Holders` mention line and returns the exact user IDs rendered."""
    deduped = tuple(dict.fromkeys(mention_user_ids))
    if not deduped:
        empty_line = "-# No initial holders assigned (all slots OPEN)."
        if max_chars is not None and len(empty_line) > max_chars:
            return _truncate_section_to_budget(text=empty_line, max_chars=max_chars), ()
        return empty_line, ()

    prefix = "**Initial Holders:** "
    total_count = len(deduped)
    eligible = deduped[:max_mentions]

    if max_chars is None:
        mentions_text = ", ".join(f"<@{uid}>" for uid in eligible)
        omitted = total_count - len(eligible)
        suffix = f" (+{omitted} more)" if omitted > 0 else ""
        return f"{prefix}{mentions_text}{suffix}", eligible

    if max_chars <= len(prefix):
        return "", ()

    # Greedily add `<@uid>` tokens while keeping space for a `(+N more)` tail if any remain.
    included: list[int] = []
    used_len = len(prefix)
    for idx, uid in enumerate(eligible):
        token = f"<@{uid}>" if idx == 0 else f", <@{uid}>"
        remaining = total_count - (idx + 1)
        tail = f" (+{remaining} more)" if remaining > 0 else ""
        if used_len + len(token) + len(tail) <= max_chars:
            included.append(uid)
            used_len += len(token)
        else:
            break

    if not included:
        holder_noun = "holder" if total_count == 1 else "holders"
        fallback = f"{prefix}{total_count} initial {holder_noun}"
        return _truncate_section_to_budget(text=fallback, max_chars=max_chars), ()

    mentions_text = ", ".join(f"<@{uid}>" for uid in included)
    omitted = total_count - len(included)
    suffix = f" (+{omitted} more)" if omitted > 0 else ""
    return f"{prefix}{mentions_text}{suffix}", tuple(included)


def _format_start_assignments_with_mentions(
    *,
    outcome: StartRotationOutcome,
    max_team_name_length: int = ROTATION_TEAM_NAME_MAX_LENGTH,
    max_slot_name_length: int = ROTATION_SLOT_NAME_MAX_LENGTH,
    max_mentions_chars: int | None = MAX_COMPACT_START_MENTIONS_CHARS,
    max_total_chars: int | None = None,
) -> tuple[str, tuple[int, ...]]:
    """Formats initial assignments in inline or compact mode and returns the rendered mention IDs."""
    if not outcome.initial_assignments:
        return "### Initial Schedule\n*No slots configured.*", ()

    grouped = _group_initial_assignments_by_team(assignments=outcome.initial_assignments)
    if len(outcome.initial_assignments) <= MAX_ROTATION_INLINE_SLOTS:
        # Inline mode (<= 25 slots): show every team and slot with individual holder/OPEN state.
        lines: list[str] = ["### Initial Schedule"]
        for team_name, team_slots in grouped:
            escaped_team = format_bounded_discord_text(
                text=team_name,
                max_length=max_team_name_length,
                escape_brackets=True,
            )
            lines.append(f"**{escaped_team}**")
            for slot in team_slots:
                lines.append(
                    _format_inline_initial_slot(
                        assignment=slot,
                        max_slot_name_length=max_slot_name_length,
                    )
                )
        rendered_mentions = tuple(dict.fromkeys(outcome.mention_user_ids))[:MAX_DISCORD_ALLOWED_USER_MENTIONS]
        return "\n".join(lines), rendered_mentions

    # Compact mode (> 25 slots): show per-team active counts plus a bounded initial-holders mention list.
    team_lines: list[str] = ["### Initial Schedule"]
    for team_name, team_slots in grouped:
        escaped_team = format_bounded_discord_text(
            text=team_name,
            max_length=max_team_name_length,
            escape_brackets=True,
        )
        active_count = sum(1 for item in team_slots if item.user_id is not None and not item.is_imminent)
        imminent_count = sum(1 for item in team_slots if item.user_id is not None and item.is_imminent)
        imminent_suffix = f" ({imminent_count} starting soon)" if imminent_count > 0 else ""
        team_lines.append(f"• **{escaped_team}** - {active_count}/{len(team_slots)} active{imminent_suffix}")

    team_section = "\n".join(team_lines)
    if max_total_chars is not None:
        mention_budget: int | None = max(0, max_total_chars - len(team_section) - 1)
    else:
        mention_budget = max_mentions_chars

    holders_line, rendered_mentions = _format_bounded_initial_holders(
        mention_user_ids=outcome.mention_user_ids,
        max_chars=mention_budget,
    )
    if not holders_line:
        return team_section, rendered_mentions
    return f"{team_section}\n{holders_line}", rendered_mentions


def build_rotation_info_sections(
    *,
    summary: RotationSummary,
    display_names: Mapping[str, str] | None = None,
    guild: discord.Guild | None = None,
    known_role_id: int | None = None,
) -> tuple[str, str | None, str, str]:
    """Builds `(header, channel, leaders, teams)` sections guaranteed to fit under 4,000 total characters."""
    header_text = format_rotation_info_header(
        summary=summary,
        guild=guild,
        known_role_id=known_role_id,
    )
    channel_text = format_rotation_info_channel(channel_id=summary.channel_id)

    # Step 1: Try full profile links and full bounded names (default for almost all cards).
    leaders_text = format_rotation_info_leaders(
        leader_ids=summary.leader_ids,
        display_names=display_names,
    )
    teams_text = format_rotation_info_teams(
        summary=summary,
        display_names=display_names,
    )
    if _sum_section_chars(sections=(header_text, channel_text, leaders_text, teams_text)) < MAX_LAYOUT_VIEW_TEXT_CHARS:
        return header_text, channel_text, leaders_text, teams_text

    # Step 2: Compact leaders to plain escaped names so long team/slot sections keep full detail.
    leaders_text = format_rotation_info_leaders(
        leader_ids=summary.leader_ids,
        display_names=display_names,
        compact=True,
    )
    if _sum_section_chars(sections=(header_text, channel_text, leaders_text, teams_text)) < MAX_LAYOUT_VIEW_TEXT_CHARS:
        return header_text, channel_text, leaders_text, teams_text

    # Step 3: Remove Discord profile URLs from inline slot holders, then progressively tighten label caps.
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
        total = _sum_section_chars(sections=(header_text, channel_text, leaders_text, teams_text))
        if total < MAX_LAYOUT_VIEW_TEXT_CHARS:
            return header_text, channel_text, leaders_text, teams_text

    # Step 4: Final safety clamp if adversarial inputs still reach the hard Discord limit.
    fixed_chars = _sum_section_chars(sections=(header_text, channel_text, leaders_text))
    remaining_for_teams = max(0, MAX_LAYOUT_VIEW_TEXT_CHARS - 1 - fixed_chars)
    return (
        header_text,
        channel_text,
        leaders_text,
        _truncate_section_to_budget(text=teams_text, max_chars=remaining_for_teams),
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
    """Builds `(header, team_inspector)` sections guaranteed to fit under 4,000 total characters."""
    header_text = format_rotation_info_header(
        summary=summary,
        guild=guild,
        known_role_id=known_role_id,
    )

    # Step 1: Try full profile links for slot holders and full bounded names.
    team_text = format_rotation_team_inspector(
        team=team,
        slots=slots,
        status=summary.status,
        display_names=display_names,
    )
    if _sum_section_chars(sections=(header_text, team_text)) < MAX_LAYOUT_VIEW_TEXT_CHARS:
        return header_text, team_text

    # Step 2: Drop slot-holder profile URLs and tighten label caps progressively if needed.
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
            status=summary.status,
            display_names=display_names,
            max_team_name_length=team_cap,
            max_slot_name_length=slot_cap,
            link_slot_users=False,
            max_user_name_length=user_cap,
        )
        if _sum_section_chars(sections=(header_text, team_text)) < MAX_LAYOUT_VIEW_TEXT_CHARS:
            return header_text, team_text

    # Step 3: Final safety clamp to enforce strictly < 4,000 characters.
    remaining_for_team = max(0, MAX_LAYOUT_VIEW_TEXT_CHARS - 1 - len(header_text))
    return header_text, _truncate_section_to_budget(text=team_text, max_chars=remaining_for_team)


def format_rotation_roster_entry(*, entry: RotationRosterMemberEntry) -> str:
    """Formats one two-line roster row with masked profile link, optional leader tag, character, job, and level."""
    return format_character_roster_row(
        user_id=entry.member.user_id,
        display_name=entry.display_name,
        character_name=entry.character_name,
        character_job=entry.character_job,
        character_level=entry.character_level,
        badge="Leader" if entry.is_leader else None,
    )


def format_rotation_members_roster(
    *,
    page: RotationMembersPage,
    entries: Sequence[RotationRosterMemberEntry],
) -> str:
    """Formats the paginated 15-member roster section for `RotationInfoView`'s roster mode."""
    roster_entries = (
        [
            CharacterRosterEntry(
                user_id=entry.member.user_id,
                display_name=entry.display_name,
                character_name=entry.character_name,
                character_job=entry.character_job,
                character_level=entry.character_level,
                badge="Leader" if entry.is_leader else None,
            )
            for entry in entries
        ]
        if page.total_count > 0 and entries
        else ()
    )
    return format_character_roster_entries(
        entries=roster_entries,
        empty_text="*No roster members in this rotation.*",
        heading="### Roster",
    )


def format_rotation_list_row(*, entry: RotationListEntry) -> str:
    """Formats one compact rotation summary row for `RotationListView`."""
    escaped_alias = escape_discord_text(text=entry.alias, escape_brackets=True)
    escaped_name = escape_discord_text(text=entry.name, escape_brackets=True)
    lock = " *(Invite-only)*" if entry.access == PartyAccess.PRIVATE else ""
    status_label = format_rotation_status_label(status=entry.status)
    team_noun = "team" if entry.team_count == 1 else "teams"
    member_noun = "member" if entry.member_count == 1 else "members"
    return (
        f"• [{escaped_alias}] **{escaped_name}**{lock} `{status_label}` • "
        f"<#{entry.channel_id}> • {entry.team_count} {team_noun} • {entry.member_count} {member_noun}"
    )


def format_rotation_list_body(*, list_page: RotationListPage) -> str:
    """Formats the body of `RotationListView` for the given alphabetical page."""
    if list_page.total_count <= 0 or not list_page.entries:
        return "No rotations have been created in this server yet."
    return "\n".join(format_rotation_list_row(entry=entry) for entry in list_page.entries)


def format_rotation_started_header(
    *,
    rotation: Rotation,
    started_at: datetime,
    horizon_end_utc: datetime,
) -> str:
    """Formats the title and start/horizon timestamp metadata for the public start announcement."""
    escaped_alias = escape_discord_text(text=rotation.party.alias, escape_brackets=True)
    escaped_name = escape_discord_text(text=rotation.party.name, escape_brackets=True)
    status_label = format_rotation_status_label(status=RotationStatus.RUNNING)
    started_ts = format_discord_timestamp(timestamp=started_at, style="t")
    started_rel = format_discord_timestamp(timestamp=started_at, style="R")
    horizon_ts = format_discord_timestamp(timestamp=horizon_end_utc, style="f")
    return (
        f"## Rotation Started - [{escaped_alias}] {escaped_name} `{status_label}`\n"
        f"-# Started {started_ts} ({started_rel}) • Schedule through {horizon_ts}"
    )


def format_rotation_started_assignments(
    *,
    outcome: StartRotationOutcome,
    max_team_name_length: int = ROTATION_TEAM_NAME_MAX_LENGTH,
    max_slot_name_length: int = ROTATION_SLOT_NAME_MAX_LENGTH,
    max_mentions_chars: int | None = MAX_COMPACT_START_MENTIONS_CHARS,
) -> str:
    """Formats initial slot assignments inline (`<= 25` slots) or compactly (`> 25` slots)."""
    text, _ = _format_start_assignments_with_mentions(
        outcome=outcome,
        max_team_name_length=max_team_name_length,
        max_slot_name_length=max_slot_name_length,
        max_mentions_chars=max_mentions_chars,
    )
    return text


def build_rotation_started_sections(*, outcome: StartRotationOutcome) -> RotationStartedSections:
    """Builds `(header, assignments, warnings)` sections guaranteed to fit strictly under 4,000 chars."""
    budget = MAX_LAYOUT_VIEW_TEXT_CHARS - 1
    header_text = format_rotation_started_header(
        rotation=outcome.rotation,
        started_at=outcome.started_at,
        horizon_end_utc=outcome.horizon_end_utc,
    )

    # Step 1: Fast path with full unbounded names, mentions, and skipped-seed details.
    assignments_text, rendered_mentions = _format_start_assignments_with_mentions(
        outcome=outcome,
        max_mentions_chars=None,
    )
    warnings_text = format_rotation_skipped_seed_warnings(
        warnings=outcome.skipped_seeds,
        max_chars=None,
    )
    if _sum_section_chars(sections=(header_text, assignments_text, warnings_text)) < MAX_LAYOUT_VIEW_TEXT_CHARS:
        return RotationStartedSections(
            header_text=header_text,
            assignments_text=assignments_text,
            warnings_text=warnings_text,
            mention_user_ids=rendered_mentions,
        )

    # Step 2: Balance assignments and warnings within the remaining budget by tightening name caps.
    remaining_after_header = max(0, budget - len(header_text))
    target_warnings_budget = (
        min(len(warnings_text or ""), max(300, remaining_after_header // 4)) if outcome.skipped_seeds else 0
    )
    assignments_budget = max(0, remaining_after_header - target_warnings_budget)
    is_compact = len(outcome.initial_assignments) > MAX_ROTATION_INLINE_SLOTS

    cap_steps: tuple[tuple[int, int], ...] = (
        (ROTATION_TEAM_NAME_MAX_LENGTH, ROTATION_SLOT_NAME_MAX_LENGTH),
        (36, 24),
        (28, 18),
        (20, 14),
        (14, 10),
        (10, 8),
        (8, 6),
    )
    for team_cap, slot_cap in cap_steps:
        assignments_text, rendered_mentions = _format_start_assignments_with_mentions(
            outcome=outcome,
            max_team_name_length=team_cap,
            max_slot_name_length=slot_cap,
            max_total_chars=assignments_budget,
        )
        if len(assignments_text) > assignments_budget:
            continue
        # In compact mode, keep tightening team names if they left zero room for initial-holder mentions.
        if is_compact and outcome.mention_user_ids and not rendered_mentions and team_cap > 8:
            continue

        remaining_for_warnings = max(0, remaining_after_header - len(assignments_text))
        warnings_text = (
            format_rotation_skipped_seed_warnings(
                warnings=outcome.skipped_seeds,
                max_chars=remaining_for_warnings,
                max_team_name_length=min(team_cap, 24),
                max_slot_name_length=min(slot_cap, 18),
                include_prerequisite_details=(remaining_for_warnings >= 500),
            )
            if outcome.skipped_seeds
            else None
        )
        if _sum_section_chars(sections=(header_text, assignments_text, warnings_text)) < MAX_LAYOUT_VIEW_TEXT_CHARS:
            return RotationStartedSections(
                header_text=header_text,
                assignments_text=assignments_text,
                warnings_text=warnings_text,
                mention_user_ids=rendered_mentions,
            )

    # Step 3: Final safety clamp for adversarial inputs so total TextDisplay content stays < 4,000 chars.
    warnings_budget = max(0, remaining_after_header // 4) if outcome.skipped_seeds else 0
    warnings_text = (
        format_rotation_skipped_seed_warnings(
            warnings=outcome.skipped_seeds,
            max_chars=warnings_budget,
            max_team_name_length=12,
            max_slot_name_length=10,
            include_prerequisite_details=False,
        )
        if outcome.skipped_seeds
        else None
    )
    if warnings_text is not None and len(warnings_text) > warnings_budget:
        warnings_text = _truncate_section_to_budget(text=warnings_text, max_chars=warnings_budget) or None

    assignments_limit = max(0, budget - len(header_text) - len(warnings_text or ""))
    assignments_text = _truncate_section_to_budget(text=assignments_text, max_chars=assignments_limit)

    # Keep only user IDs whose `<@uid>` mention actually survived truncation, capped at Discord's 100-user limit.
    surviving_mentions = tuple(
        uid for uid in dict.fromkeys(outcome.mention_user_ids) if f"<@{uid}>" in assignments_text
    )[:MAX_DISCORD_ALLOWED_USER_MENTIONS]
    return RotationStartedSections(
        header_text=header_text,
        assignments_text=assignments_text,
        warnings_text=warnings_text,
        mention_user_ids=surviving_mentions,
    )


def format_rotation_stopped_card(*, outcome: StopRotationOutcome) -> str:
    """Formats the non-pinging public confirmation card when a running rotation is stopped."""
    rotation = outcome.rotation
    escaped_alias = escape_discord_text(text=rotation.party.alias, escape_brackets=True)
    escaped_name = escape_discord_text(text=rotation.party.name, escape_brackets=True)
    status_label = format_rotation_status_label(status=RotationStatus.STOPPED)
    stopped_ts = format_discord_timestamp(timestamp=outcome.stopped_at, style="t")
    stopped_rel = format_discord_timestamp(timestamp=outcome.stopped_at, style="R")

    ended_noun = "shift" if outcome.truncated_shift_count == 1 else "shifts"
    cleared_noun = "shift" if outcome.deleted_future_shift_count == 1 else "shifts"
    lines: list[str] = [
        f"## Rotation Stopped - [{escaped_alias}] {escaped_name} `{status_label}`",
        f"-# Stopped {stopped_ts} ({stopped_rel})",
        "",
        (
            f"• Ended **{outcome.truncated_shift_count}** active {ended_noun} and cleared "
            f"**{outcome.deleted_future_shift_count}** upcoming {cleared_noun}."
        ),
    ]
    if outcome.cancelled_fill_request_count > 0:
        fill_noun = "fill request" if outcome.cancelled_fill_request_count == 1 else "fill requests"
        lines.append(f"• Cancelled **{outcome.cancelled_fill_request_count}** active {fill_noun}.")
    if outcome.deleted_opt_out_count > 0:
        opt_out_noun = "opt-out" if outcome.deleted_opt_out_count == 1 else "opt-outs"
        lines.append(f"• Cleared **{outcome.deleted_opt_out_count}** scheduled {opt_out_noun}.")
    lines.append("-# Roster members, teams, slots, and priority lists were preserved. Run `/rotation start` to resume.")
    return "\n".join(lines)
