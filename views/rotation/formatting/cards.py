from collections.abc import Mapping, Sequence

import discord

from data.party.constants import PartyAccess
from data.rotation.types import (
    RotationListEntry,
    RotationListPage,
    RotationMembersPage,
    RotationSummary,
    RotationTeamSummary,
)
from services.rotation.types import RotationRosterMemberEntry
from utils.text import escape_discord_text
from views.party.formatting import format_party_profile_link
from views.rotation.formatting.common import (
    LEADERLESS_ROTATION_NOTICE,
    format_rotation_access_label,
    format_rotation_status_label,
    format_rotation_title,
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
) -> str:
    """Formats the leaders section for `RotationInfoView`."""
    if not leader_ids:
        return f"### Leaders\n{LEADERLESS_ROTATION_NOTICE}"
    rows = [
        f"• {format_party_profile_link(user_id=leader_id, display_name=(display_names or {}).get(str(leader_id)))}"
        for leader_id in leader_ids
    ]
    return "### Leaders\n" + "\n".join(rows)


def format_rotation_info_teams(*, teams: Sequence[RotationTeamSummary]) -> str:
    """Formats the configured teams section for `RotationInfoView`."""
    if not teams:
        return "### Teams\n*No teams configured yet.*"
    rows: list[str] = []
    for team in teams:
        escaped_name = escape_discord_text(text=team.name, escape_brackets=True)
        slot_noun = "slot" if team.slot_count == 1 else "slots"
        rows.append(f"• **{escaped_name}** ({team.slot_count} {slot_noun})")
    return "### Teams\n" + "\n".join(rows)


def format_rotation_roster_entry(*, entry: RotationRosterMemberEntry) -> str:
    """Formats one roster row with masked profile link, optional leader tag, active character, and level."""
    profile_link = format_party_profile_link(
        user_id=entry.member.user_id,
        display_name=entry.display_name,
    )
    leader_badge = " (Leader)" if entry.is_leader else ""
    if entry.character_name is None:
        char_part = "*No character registered*"
    else:
        escaped_char = escape_discord_text(text=entry.character_name, escape_brackets=True)
        if entry.character_level is not None:
            char_part = f"{escaped_char} (Lv. {entry.character_level})"
        else:
            char_part = escaped_char
    return f"• {profile_link}{leader_badge}: {char_part}"


def format_rotation_members_roster(
    *,
    page: RotationMembersPage,
    entries: Sequence[RotationRosterMemberEntry],
) -> str:
    """Formats the paginated 15-member roster section for `RotationInfoView`'s roster mode."""
    if page.total_count <= 0 or not entries:
        return "### Roster\n*No roster members in this rotation.*"
    rows = [format_rotation_roster_entry(entry=entry) for entry in entries]
    return "### Roster\n" + "\n".join(rows)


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
