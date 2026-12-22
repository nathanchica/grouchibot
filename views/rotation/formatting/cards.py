from collections.abc import Mapping, Sequence

import discord

from data.party.constants import PartyAccess
from data.rotation.constants import (
    ROTATION_SLOT_NAME_MAX_LENGTH,
    ROTATION_TEAM_NAME_MAX_LENGTH,
    RotationCheckinStatus,
    RotationStatus,
)
from data.rotation.types import (
    RotationListEntry,
    RotationListPage,
    RotationMembersPage,
    RotationSlotSummary,
    RotationSummary,
    RotationTeamSummary,
)
from services.rotation.types import RotationRosterMemberEntry
from utils.text import escape_discord_text, format_bounded_discord_text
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
    MAX_LAYOUT_VIEW_TEXT_CHARS,
    MAX_ROTATION_INLINE_SLOTS,
    format_rotation_access_label,
    format_rotation_slot_duration,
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
    member_noun = pluralize(count=member_count, singular="member")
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
        summary_text = format_rotation_team_status_summary(team=team, status=summary.status)
        rows.append(f"• **{escaped_team}** - {summary_text}")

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
    if sum_section_chars(sections=(header_text, channel_text, leaders_text, teams_text)) < MAX_LAYOUT_VIEW_TEXT_CHARS:
        return header_text, channel_text, leaders_text, teams_text

    # Step 2: Compact leaders to plain escaped names so long team/slot sections keep full detail.
    leaders_text = format_rotation_info_leaders(
        leader_ids=summary.leader_ids,
        display_names=display_names,
        compact=True,
    )
    if sum_section_chars(sections=(header_text, channel_text, leaders_text, teams_text)) < MAX_LAYOUT_VIEW_TEXT_CHARS:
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
        total = sum_section_chars(sections=(header_text, channel_text, leaders_text, teams_text))
        if total < MAX_LAYOUT_VIEW_TEXT_CHARS:
            return header_text, channel_text, leaders_text, teams_text

    # Step 4: Final safety clamp if adversarial inputs still reach the hard Discord limit.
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
    if sum_section_chars(sections=(header_text, team_text)) < MAX_LAYOUT_VIEW_TEXT_CHARS:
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
        if sum_section_chars(sections=(header_text, team_text)) < MAX_LAYOUT_VIEW_TEXT_CHARS:
            return header_text, team_text

    # Step 3: Final safety clamp to enforce strictly < 4,000 characters.
    remaining_for_team = max(0, MAX_LAYOUT_VIEW_TEXT_CHARS - 1 - len(header_text))
    return header_text, truncate_section_to_budget(text=team_text, max_chars=remaining_for_team)


def build_rotation_roster_entries(
    *,
    entries: Sequence[RotationRosterMemberEntry],
) -> list[CharacterRosterEntry]:
    """Converts `RotationRosterMemberEntry` rows into `CharacterRosterEntry` rows for roster and select rendering."""
    return [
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


def format_rotation_roster_entry(
    *,
    entry: RotationRosterMemberEntry,
    index: int = 1,
    index_width: int | None = None,
) -> str:
    """Formats one code-numbered two-line roster row with character first and indented user mention + leader tag."""
    return format_character_roster_row(
        user_id=entry.member.user_id,
        character_name=entry.character_name,
        character_job=entry.character_job,
        character_level=entry.character_level,
        badge="Leader" if entry.is_leader else None,
        index=index,
        index_width=index_width,
    )


def format_rotation_members_roster(
    *,
    page: RotationMembersPage,
    entries: Sequence[RotationRosterMemberEntry],
    roster_entries: Sequence[CharacterRosterEntry] | None = None,
) -> str:
    """Formats the paginated 15-member roster section for `RotationInfoView`'s roster mode."""
    resolved_entries = (
        roster_entries
        if roster_entries is not None
        else (build_rotation_roster_entries(entries=entries) if page.total_count > 0 and entries else ())
    )
    start_index = max(0, page.page) * max(1, page.page_size) + 1
    return format_character_roster_entries(
        entries=resolved_entries,
        empty_text="*No roster members in this rotation.*",
        heading="### Roster",
        start_index=start_index,
    )


def format_rotation_list_row(*, entry: RotationListEntry) -> str:
    """Formats one compact rotation summary row for `RotationListView`."""
    escaped_alias = escape_discord_text(text=entry.alias, escape_brackets=True)
    escaped_name = escape_discord_text(text=entry.name, escape_brackets=True)
    lock = " *(Invite-only)*" if entry.access == PartyAccess.PRIVATE else ""
    status_label = format_rotation_status_label(status=entry.status)
    team_noun = pluralize(count=entry.team_count, singular="team")
    member_noun = pluralize(count=entry.member_count, singular="member")
    return (
        f"• [{escaped_alias}] **{escaped_name}**{lock} `{status_label}` • "
        f"<#{entry.channel_id}> • {entry.team_count} {team_noun} • {entry.member_count} {member_noun}"
    )


def format_rotation_list_body(*, list_page: RotationListPage) -> str:
    """Formats the body of `RotationListView` for the given alphabetical page."""
    if list_page.total_count <= 0 or not list_page.entries:
        return "No rotations have been created in this server yet."
    return "\n".join(format_rotation_list_row(entry=entry) for entry in list_page.entries)
