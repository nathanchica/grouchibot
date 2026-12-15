import math
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from datetime import timedelta
from typing import Final, assert_never

import discord

from data.classicrank.constants import CLASSICRANK_TEXT_FIELD_MAX_LENGTH
from data.party.constants import (
    DEFAULT_PARTY_MEMBERS_PAGE_SIZE,
    DEFAULT_PARTY_PAGE_SIZE,
    PARTY_ALIAS_MAX_LENGTH,
    PARTY_BIO_MAX_LENGTH,
    PARTY_DESCRIPTION_MAX_LENGTH,
    PARTY_MAX_LEADERS,
    PARTY_MAX_MEMBERS,
    PARTY_NAME_MAX_LENGTH,
    PartyAccess,
    PartyCategory,
    PartyMembershipType,
)
from data.party.models import Party, PartyMember
from data.party.types import (
    PartyListEntry,
    PartyListPage,
    PartyMembersPage,
    PartySummary,
)
from data.server_config.constants import DEFAULT_EMBED_COLOR
from services.availability.types import (
    AVAILABILITY_FIND_LOOKAHEAD_DAYS,
    MINUTES_PER_DAY,
    require_positive_int,
)
from services.errors import CommonErrorCode, EmptyErrorContext
from services.party.errors import PartyError, PartyErrorCode, PartyErrorContext
from services.party.types import (
    PARTY_AVAILABILITY_PAGE_SIZE,
    AddPartyMembersOutcome,
    AvailablePartyMemberEntry,
    DemotePartyLeadersOutcome,
    EditPartyResult,
    JoinPartyResult,
    LeavePartyResult,
    MovePartyMemberOutcome,
    PartyAvailabilityResult,
    PartyRoleWarningCode,
    PartySelfInfoResult,
    PromotePartyLeadersOutcome,
    RemovePartyMemberResult,
    UpdatePartyChannelResult,
    UpdatePartySelfResult,
)
from utils.constants import GUILD_ONLY_ERROR
from utils.duration import DurationErrorCode, DurationErrorContext
from utils.text import (
    escape_discord_text,
    format_code_preview,
    format_discord_timestamp,
    format_english_list,
    normalize_single_line,
)
from views.common import format_duration_error

PARTY_EMBED_COLOR: Final[int] = DEFAULT_EMBED_COLOR.hex_value
PARTY_VIEW_TIMEOUT_SECONDS: Final[float] = 300.0
PARTY_DELETE_TIMEOUT_SECONDS: Final[float] = 60.0
PARTY_MODAL_TIMEOUT_SECONDS: Final[float] = 300.0
PARTY_PAGE_SIZE: Final[int] = DEFAULT_PARTY_PAGE_SIZE
PARTY_MEMBERS_PAGE_SIZE: Final[int] = DEFAULT_PARTY_MEMBERS_PAGE_SIZE
MAX_PARTY_MEMBER_NAME_LENGTH: Final[int] = 16
MAX_PARTY_SELF_NAME_LENGTH: Final[int] = 32
MAX_PARTY_AVAILABILITY_NAME_LENGTH: Final[int] = 32
PARTY_SELF_PASSPORT_MIN_WIDTH_CHARS: Final[int] = 32

PARTY_NO_LONGER_EXISTS_ERROR: Final[str] = "This party no longer exists."
LEADERLESS_PARTY_NOTICE: Final[str] = "This party currently has no leaders."
PARTY_BECAME_LEADERLESS_NOTICE: Final[str] = (
    "This party now has no leaders. A server admin will need to promote a new leader."
)
_PRIVATE_EMPTY_RECOVERY_SUFFIX: Final[str] = (
    "only a server admin can join, add members, promote a leader, edit, or delete it."
)
PRIVATE_EMPTY_PARTY_NOTICE: Final[str] = (
    f"Because this party is private, empty, and has no leaders, {_PRIVATE_EMPTY_RECOVERY_SUFFIX}"
)

CATEGORY_DISPLAY_NAMES: Final[dict[PartyCategory, str]] = {
    PartyCategory.TRAINING: "Training",
    PartyCategory.BOSS: "Boss",
    PartyCategory.QUEST: "Quest",
    PartyCategory.MOVIE: "Movie",
    PartyCategory.SERIES: "Series",
    PartyCategory.OTHER: "Other",
}

_ROLE_WARNING_MESSAGES: Final[dict[PartyRoleWarningCode, str]] = {
    "role_create_missing_permissions": (
        "Could not create a Discord role for this party because I am missing the **Manage Roles** permission."
    ),
    "role_create_failed": "Could not create a Discord role for this party due to a Discord API error.",
    "divider_role_missing": (
        "Created the party role at the default position because the configured party divider role no longer exists."
    ),
    "divider_role_above_bot": (
        "Created the party role at the default position because the configured party divider role is at or above "
        "my highest role."
    ),
    "role_position_failed": (
        "Created the party role, but could not position it under the configured party divider role."
    ),
    "role_assign_missing_permissions": (
        "Could not assign the party role because I am missing **Manage Roles** or the role is at/above my highest role."
    ),
    "role_assign_failed": "Could not assign the party role due to a Discord API error.",
    "role_unassign_missing_permissions": (
        "Could not remove the party role because I am missing **Manage Roles** or the role is at/above my highest role."
    ),
    "role_unassign_failed": "Could not remove the party role due to a Discord API error.",
    "expired_role_unassign_missing_permissions": (
        "Could not remove the party role from expired temporary member(s) because I am missing **Manage Roles** "
        "or the role is at/above my highest role."
    ),
    "expired_role_unassign_failed": (
        "Could not remove the party role from expired temporary member(s) due to a Discord API error."
    ),
    "role_rename_missing_permissions": (
        "Could not rename the party role because I am missing **Manage Roles** or the role is at/above my highest role."
    ),
    "role_rename_failed": "Could not rename the party role due to a Discord API error.",
    "role_delete_missing_permissions": (
        "Could not delete the party role because I am missing **Manage Roles** or the role is at/above my highest role."
    ),
    "role_delete_failed": "Could not delete the party role due to a Discord API error.",
    "role_missing": "This party's Discord role no longer exists in the server.",
}


def format_party_role_warnings(*, warnings: Sequence[PartyRoleWarningCode]) -> str | None:
    """Formats deduplicated user-facing warning lines for party role sync failures."""
    deduped = tuple(dict.fromkeys(warnings))
    if not deduped:
        return None
    return "\n".join(_ROLE_WARNING_MESSAGES[code] for code in deduped)


def _append_role_warnings(*, text: str, warnings: Sequence[PartyRoleWarningCode]) -> str:
    formatted_warnings = format_party_role_warnings(warnings=warnings)
    if formatted_warnings is None:
        return text
    return f"{text}\n{formatted_warnings}"


def _format_move_role_warnings(
    *,
    warnings: Sequence[PartyRoleWarningCode],
    from_alias: str,
    to_alias: str,
) -> str | None:
    """Formats deduplicated role warning lines with party aliases for two-party moves."""
    deduped = tuple(dict.fromkeys(warnings))
    if not deduped:
        return None
    move_messages: dict[PartyRoleWarningCode, str] = {
        "role_unassign_missing_permissions": (
            f"Could not remove the party role for `{from_alias}` because I am missing **Manage Roles** "
            "or the role is at/above my highest role."
        ),
        "role_unassign_failed": f"Could not remove the party role for `{from_alias}` due to a Discord API error.",
        "role_assign_missing_permissions": (
            f"Could not assign the party role for `{to_alias}` because I am missing **Manage Roles** "
            "or the role is at/above my highest role."
        ),
        "role_assign_failed": f"Could not assign the party role for `{to_alias}` due to a Discord API error.",
        "role_missing": f"Party `{to_alias}`'s Discord role no longer exists in the server.",
    }
    return "\n".join(move_messages.get(code, _ROLE_WARNING_MESSAGES[code]) for code in deduped)


def format_party_category_label(*, category: PartyCategory) -> str:
    """Returns the human-readable badge label for a party category."""
    return CATEGORY_DISPLAY_NAMES[category]


def format_party_access_label(*, access: PartyAccess) -> str:
    """Returns the human-readable access mode label (`Public` or `Invite-only`)."""
    if access == PartyAccess.PRIVATE:
        return "Invite-only"
    return "Public"


def format_party_member_name(
    *,
    user_id: str | int,
    display_name: str | None = None,
    max_length: int = MAX_PARTY_MEMBER_NAME_LENGTH,
) -> str:
    """Formats a compact, escaped single-line display name bounded by `max_length`."""
    if max_length <= 0:
        raise ValueError("max_length must be positive")
    normalized = normalize_single_line(text=display_name) if display_name is not None else None
    raw_label = normalized if normalized is not None else f"User {user_id}"
    truncated = (
        raw_label if len(raw_label) <= max_length else (f"{raw_label[: max_length - 1]}…" if max_length > 1 else "…")
    )
    escaped = escape_discord_text(text=truncated, escape_brackets=True)
    if len(escaped) <= max_length:
        return escaped
    for cut in range(len(truncated) - 1, 0, -1):
        candidate = f"{raw_label[:cut]}…" if max_length > 1 else "…"
        escaped_candidate = escape_discord_text(text=candidate, escape_brackets=True)
        if len(escaped_candidate) <= max_length:
            return escaped_candidate
    return "…"


def format_party_profile_link(
    *,
    user_id: str | int,
    display_name: str | None = None,
    max_length: int = MAX_PARTY_MEMBER_NAME_LENGTH,
) -> str:
    """Formats a clickable masked Discord profile link `[display_name](https://discord.com/users/{id})`."""
    label = format_party_member_name(
        user_id=user_id,
        display_name=display_name,
        max_length=max_length,
    )
    return f"[{label}](https://discord.com/users/{user_id})"


def format_party_member_row(
    *,
    member: PartyMember,
    leader_ids: Sequence[int] | AbstractSet[int],
    display_names: Mapping[str, str] | None = None,
) -> str:
    """Formats a single compact member roster entry with masked profile link, leader badge, and bio."""
    profile_link = format_party_profile_link(
        user_id=member.user_id,
        display_name=(display_names or {}).get(str(member.user_id)),
    )
    leader_badge = " (Leader)" if member.user_id in leader_ids else ""

    if member.bio:
        escaped_bio = escape_discord_text(text=member.bio, escape_brackets=True)
        return f"• {profile_link}{leader_badge}: {escaped_bio}"
    return f"• {profile_link}{leader_badge}"


def format_party_title(*, alias: str, name: str) -> str:
    """Formats the shared `## [alias] Name` heading for party cards."""
    escaped_alias = escape_discord_text(text=alias, escape_brackets=True)
    escaped_name = escape_discord_text(text=name, escape_brackets=True)
    return f"## [{escaped_alias}] {escaped_name}"


def format_party_channel_display(*, channel_id: int | None) -> str:
    """Formats a party's attached channel mention or `Not set` for display."""
    if channel_id is None:
        return "Not set"
    return f"<#{channel_id}>"


def format_party_channel_updated_note(*, result: UpdatePartyChannelResult) -> str:
    """Formats the inline status note shown after updating or clearing a party's channel."""
    if not result.changed:
        return "No changes were made."
    if result.party.channel_id is None:
        return "Cleared the attached channel."
    return f"Attached <#{result.party.channel_id}> to this party."


def format_party_info_header(
    *,
    party: PartySummary,
    guild: discord.Guild | None = None,
    known_role_id: int | None = None,
) -> str:
    """Formats the title, optional role + member count metadata, and description header for `PartyInfoView`."""
    category_label = format_party_category_label(category=party.category)
    access_suffix = (
        f" *({format_party_access_label(access=party.access)})*" if party.access == PartyAccess.PRIVATE else ""
    )
    show_role = False
    if party.role_id is not None:
        if known_role_id is not None and party.role_id == known_role_id:
            show_role = True
        else:
            get_role = getattr(guild, "get_role", None) if guild is not None else None
            show_role = get_role(party.role_id) is not None if callable(get_role) else True
    role_prefix = f"<@&{party.role_id}> • " if show_role and party.role_id is not None else ""
    member_count = party.member_count
    member_noun = "member" if member_count == 1 else "members"
    party_title = format_party_title(alias=party.alias, name=party.name)

    lines: list[str] = [
        f"{party_title} `{category_label}`",
        f"-# {role_prefix}{member_count} {member_noun}{access_suffix}",
    ]
    if party.description:
        party_description = escape_discord_text(text=party.description, escape_brackets=True)
        lines.append(f"\n{party_description}")
    return "\n".join(lines)


def format_party_info_channel(*, channel_id: int | None) -> str | None:
    """Formats the attached channel section for `PartyInfoView`, or `None` when unset."""
    if channel_id is None:
        return None
    # Always render `<#id>` directly so uncached private or archived threads still resolve for authorized users.
    return f"### Channel\n<#{channel_id}>"


def format_party_info_leaders(
    *,
    leader_ids: Sequence[int],
    display_names: Mapping[str, str] | None = None,
) -> str:
    """Formats the leaders section for `PartyInfoView` (profile links only, no bios)."""
    if not leader_ids:
        return f"### Leaders\n{LEADERLESS_PARTY_NOTICE}"
    rows = [
        f"• {format_party_profile_link(user_id=leader_id, display_name=(display_names or {}).get(str(leader_id)))}"
        for leader_id in leader_ids
    ]
    return "### Leaders\n" + "\n".join(rows)


def format_party_members_roster(
    *,
    page: PartyMembersPage,
    leader_ids: Sequence[int] | AbstractSet[int],
    display_names: Mapping[str, str] | None = None,
) -> str:
    """Formats the current 15-member roster slice for `PartyInfoView`'s members view."""
    if page.total_count <= 0 or not page.members:
        return "### Members\n*No active members in this party.*"
    rows = [
        format_party_member_row(
            member=member,
            leader_ids=leader_ids,
            display_names=display_names,
        )
        for member in page.members
    ]
    return "### Members\n" + "\n".join(rows)


def format_party_pagination_footer(
    *,
    page: int,
    total_pages: int,
    total_count: int,
    singular: str,
    plural: str,
) -> str:
    """Formats the compact `-# Page X of Y` footer line for paginated party LayoutViews."""
    noun = singular if total_count == 1 else plural
    if total_pages > 1:
        return f"-# Page {page + 1} of {total_pages} • {total_count} {noun}"
    return f"-# {total_count} {noun}"


def format_party_list_row(*, entry: PartyListEntry) -> str:
    """Formats a compact single-line server party summary row for `PartyListView`."""
    lock = " *(Invite-only)*" if entry.access == PartyAccess.PRIVATE else ""
    escaped_alias = escape_discord_text(text=entry.alias, escape_brackets=True)
    escaped_name = escape_discord_text(text=entry.name, escape_brackets=True)
    category_label = format_party_category_label(category=entry.category)
    return f"• [{escaped_alias}] **{escaped_name}** {lock} `{category_label}`"


def format_party_list_body(*, list_page: PartyListPage, has_active_filters: bool = False) -> str:
    """Formats the body of `PartyListView` for the given alphabetical page."""
    if list_page.total_count <= 0 or not list_page.entries:
        if has_active_filters:
            return "No parties match the selected filters."
        return "No parties have been created in this server yet."
    return "\n".join(format_party_list_row(entry=entry) for entry in list_page.entries)


def format_availability_remaining_duration(
    *,
    remaining: timedelta,
    extends_beyond_lookahead: bool = False,
    lookahead_days: int = AVAILABILITY_FIND_LOOKAHEAD_DAYS,
) -> str:
    """Formats remaining continuous availability concisely (e.g. `2 hrs`, `1 hr 30 mins`, `7+ days`)."""
    if not isinstance(remaining, timedelta) or remaining <= timedelta(0):
        raise ValueError("remaining must be a positive timedelta")
    lookahead = require_positive_int(value=lookahead_days, name="lookahead_days")

    if extends_beyond_lookahead:
        return f"{lookahead}+ day" if lookahead == 1 else f"{lookahead}+ days"

    total_seconds = remaining.total_seconds()
    if total_seconds < 60:
        return "<1 min"

    total_minutes = round(total_seconds / 60)
    days, rem = divmod(total_minutes, MINUTES_PER_DAY)
    hours, minutes = divmod(rem, 60)

    parts: list[str] = []
    if days:
        parts.append("1 day" if days == 1 else f"{days} days")
    if hours:
        parts.append("1 hr" if hours == 1 else f"{hours} hrs")
    if minutes:
        parts.append("1 min" if minutes == 1 else f"{minutes} mins")
    return " ".join(parts)


def format_party_availability_header(*, result: PartyAvailabilityResult) -> str:
    """Formats the `[alias] Name` heading and localized queried timestamp for `PartyAvailabilityView`."""
    title = format_party_title(alias=result.summary.alias, name=result.summary.name)
    if result.is_now:
        subtitle = f"-# Available now • {format_discord_timestamp(timestamp=result.target_utc, style='F')}"
    else:
        full_ts = format_discord_timestamp(timestamp=result.target_utc, style="F")
        rel_ts = format_discord_timestamp(timestamp=result.target_utc, style="R")
        subtitle = f"-# Available at {full_ts} ({rel_ts})"
    return f"{title}\n{subtitle}"


def _format_available_member_details(*, entry: AvailablePartyMemberEntry) -> str | None:
    if entry.classicrank_character is None:
        return None
    cr = entry.classicrank_character
    raw_job = normalize_single_line(text=cr.job) if isinstance(cr.job, str) else None
    if raw_job is not None:
        bounded_job = (
            raw_job
            if len(raw_job) <= CLASSICRANK_TEXT_FIELD_MAX_LENGTH
            else f"{raw_job[: CLASSICRANK_TEXT_FIELD_MAX_LENGTH - 1]}…"
        )
        return f"{escape_discord_text(text=bounded_job, escape_brackets=True)} Lv. {cr.level}"
    return f"Lv. {cr.level}"


def format_party_availability_entry(
    *,
    index: int,
    entry: AvailablePartyMemberEntry,
    lookahead_days: int = AVAILABILITY_FIND_LOOKAHEAD_DAYS,
) -> str:
    """Formats one two-line available party member entry with profile link, optional job/level, and duration."""
    idx = require_positive_int(value=index, name="index")
    profile_link = format_party_profile_link(
        user_id=entry.user_id,
        display_name=entry.display_name,
        max_length=MAX_PARTY_AVAILABILITY_NAME_LENGTH,
    )
    details = _format_available_member_details(entry=entry)
    line1 = f"**{idx}.** {profile_link} ({details})" if details is not None else f"**{idx}.** {profile_link}"
    duration_label = format_availability_remaining_duration(
        remaining=entry.remaining,
        extends_beyond_lookahead=entry.extends_beyond_lookahead,
        lookahead_days=lookahead_days,
    )
    return f"{line1}\n-# for {duration_label}"


def format_party_availability_body(
    *,
    result: PartyAvailabilityResult,
    page: int = 0,
    page_size: int = PARTY_AVAILABILITY_PAGE_SIZE,
    entity_label: str = "party",
) -> str:
    """Formats the paginated body of `PartyAvailabilityView` (10 entries per page by default)."""
    size = require_positive_int(value=page_size, name="page_size")
    if result.is_empty:
        if result.summary.member_count == 0:
            return f"No active members in this {entity_label}."
        if result.is_now:
            return f"No members of this {entity_label} are available right now."
        return f"No members of this {entity_label} are available at that time."

    total_pages = max(1, math.ceil(len(result.entries) / size))
    clamped_page = max(0, min(page, total_pages - 1))
    start = clamped_page * size
    page_entries = result.entries[start : start + size]
    return "\n".join(
        format_party_availability_entry(
            index=start + offset + 1,
            entry=entry,
            lookahead_days=result.lookahead_days,
        )
        for offset, entry in enumerate(page_entries)
    )


def format_party_self_header(*, party: Party, note: str | None = None) -> str:
    """Formats the `[alias] Name` heading and optional status note for `PartySelfView`."""
    title = format_party_title(alias=party.alias, name=party.name)
    if note:
        return f"{title}\n{note}"
    return title


def format_party_self_passport_header(
    *,
    user_id: str | int,
    display_name: str | None = None,
) -> str:
    """Formats the masked profile link heading for `PartySelfView`'s user passport.

    Trailing em-spaces terminated by ZWSP keep Discord from shrink-wrapping the
    passport container too tightly against short fields and the right-hand thumbnail.
    """
    profile_link = format_party_profile_link(
        user_id=user_id,
        display_name=display_name,
        max_length=MAX_PARTY_SELF_NAME_LENGTH,
    )
    normalized = normalize_single_line(text=display_name) if display_name is not None else None
    raw_label = normalized if normalized is not None else f"User {user_id}"
    visible_len = min(len(raw_label), MAX_PARTY_SELF_NAME_LENGTH)
    pad_em_spaces = max(0, (PARTY_SELF_PASSPORT_MIN_WIDTH_CHARS - visible_len) // 2)
    width_padding = f"{'\u2003' * pad_em_spaces}\u200b" if pad_em_spaces > 0 else ""
    return f"### {profile_link}{width_padding}"


def format_party_self_details(*, self_info: PartySelfInfoResult) -> str:
    """Formats the caller's membership detail lines for `PartySelfView`'s user passport."""
    member = self_info.member
    role_text = "**Leader**" if self_info.is_leader else "Member"
    type_text = "Temporary" if member.membership_type == PartyMembershipType.TEMPORARY else "Permanent"
    joined_text = format_discord_timestamp(timestamp=member.joined_at, style="D")
    bio_text = escape_discord_text(text=member.bio, escape_brackets=True) if member.bio else "*Not set*"

    lines: list[str] = [
        f"- **Role:** {role_text}",
        f"- **Membership:** {type_text}",
    ]
    if member.membership_type == PartyMembershipType.TEMPORARY and member.expires_at is not None:
        expires_text = (
            f"{format_discord_timestamp(timestamp=member.expires_at, style='F')} "
            f"({format_discord_timestamp(timestamp=member.expires_at, style='R')})"
        )
        lines.append(f"- **Expires:** {expires_text}")
    lines.append(f"- **Joined:** {joined_text}")
    lines.append(f"- **Bio:** {bio_text}")
    return "\n".join(lines)


def format_party_self_body(
    *,
    self_info: PartySelfInfoResult,
    display_name: str | None = None,
    note: str | None = None,
) -> str:
    """Formats the caller's membership detail body for `PartySelfView`."""
    header = format_party_self_header(party=self_info.party, note=note)
    passport_header = format_party_self_passport_header(
        user_id=self_info.member.user_id,
        display_name=display_name,
    )
    details = format_party_self_details(self_info=self_info)
    return f"{header}\n{passport_header}\n{details}"


def format_party_created_message(
    *,
    party: Party,
    role_warnings: Sequence[PartyRoleWarningCode] = (),
) -> str:
    """Formats confirmation text after creating a party."""
    escaped_name = escape_discord_text(text=party.name, escape_brackets=True)
    return _append_role_warnings(
        text=f"Created party **{escaped_name}** (`{party.alias}`).",
        warnings=role_warnings,
    )


def format_party_display_update_failed_message(*, confirmation: str, changed: bool = True) -> str:
    """Appends a notice that the submission succeeded even though the display could not be updated."""
    suffix = (
        "The change succeeded, but the display could not be updated."
        if changed
        else "The display could not be updated."
    )
    return f"{confirmation}\n{suffix}"


def format_party_joined_message(
    *,
    result: JoinPartyResult,
    actor_id: str | int | None = None,
) -> str:
    """Formats confirmation text after joining a party."""
    escaped_name = escape_discord_text(text=result.party.name, escape_brackets=True)
    subject = f"<@{actor_id}> joined" if actor_id is not None else "Joined"
    if result.member.membership_type == PartyMembershipType.TEMPORARY and result.member.expires_at is not None:
        expiry_rel = format_discord_timestamp(timestamp=result.member.expires_at, style="R")
        mode_text = f"as a **temporary** member (expires {expiry_rel})"
    else:
        mode_text = "as a **permanent** member"

    bio_suffix = (
        f"\n**Bio:** {escape_discord_text(text=result.member.bio, escape_brackets=True)}" if result.member.bio else ""
    )
    return _append_role_warnings(
        text=f"{subject} **{escaped_name}** (`{result.party.alias}`) {mode_text}.{bio_suffix}",
        warnings=result.role_warnings,
    )


def format_party_edited_message(*, result: EditPartyResult) -> str:
    """Formats confirmation text after editing a party's metadata."""
    party = result.party
    previous = result.previous
    escaped_name = escape_discord_text(text=party.name, escape_brackets=True)
    alias_note = f" (renamed from `{previous.alias}`)" if previous.alias != party.alias else ""
    category_label = format_party_category_label(category=party.category)
    access_label = format_party_access_label(access=party.access)
    desc_line = (
        f"\n**Description:** {escape_discord_text(text=party.description, escape_brackets=True)}"
        if party.description
        else ""
    )
    return _append_role_warnings(
        text=(
            f"Updated party **{escaped_name}** (`{party.alias}`){alias_note}: "
            f"{category_label} • {access_label}.{desc_line}"
        ),
        warnings=result.role_warnings,
    )


def format_party_self_updated_note(*, result: UpdatePartySelfResult) -> str:
    """Formats the inline confirmation note shown after submitting `Edit My Info`."""
    if result.upgraded and result.bio_changed:
        base = "Upgraded your membership to **Permanent** and updated your bio."
    elif result.upgraded:
        base = "Upgraded your membership to **Permanent**."
    elif result.bio_changed:
        base = "Updated your bio."
    else:
        base = "No changes were made."
    return _append_role_warnings(text=base, warnings=result.role_warnings)


def format_party_left_message(
    *,
    result: LeavePartyResult,
    actor_id: str | int | None = None,
) -> str:
    """Formats confirmation text after leaving a party."""
    escaped_name = escape_discord_text(text=result.party.name, escape_brackets=True)
    subject = f"<@{actor_id}> left" if actor_id is not None else "You left"
    parts: list[str] = [f"{subject} **{escaped_name}** (`{result.party.alias}`)."]
    if result.became_empty:
        parts.append("The party is now empty.")
        if result.is_private and result.is_leaderless:
            parts.append(PRIVATE_EMPTY_PARTY_NOTICE)
    return _append_role_warnings(text=" ".join(parts), warnings=result.role_warnings)


def format_party_members_added_message(*, outcome: AddPartyMembersOutcome) -> str:
    """Formats confirmation text after adding permanent or temporary members to a party."""
    escaped_name = escape_discord_text(text=outcome.party.name, escape_brackets=True)
    if not outcome.added_user_ids:
        skipped_mentions = format_english_list(items=[f"<@{uid}>" for uid in outcome.skipped_user_ids])
        verb = "is" if len(outcome.skipped_user_ids) == 1 else "are"
        return _append_role_warnings(
            text=f"{skipped_mentions} {verb} already in **{escaped_name}** (`{outcome.party.alias}`).",
            warnings=outcome.role_warnings,
        )

    added_mentions = format_english_list(items=[f"<@{uid}>" for uid in outcome.added_user_ids])
    if outcome.membership_type == PartyMembershipType.TEMPORARY and outcome.expires_at is not None:
        expiry_rel = format_discord_timestamp(timestamp=outcome.expires_at, style="R")
        mode_text = f"as temporary member(s) (expires {expiry_rel})"
    else:
        mode_text = "as permanent member(s)"

    parts: list[str] = [f"Added {added_mentions} to **{escaped_name}** (`{outcome.party.alias}`) {mode_text}."]
    if outcome.skipped_user_ids:
        skipped_mentions = format_english_list(items=[f"<@{uid}>" for uid in outcome.skipped_user_ids])
        parts.append(f"(Skipped already-joined: {skipped_mentions}.)")
    return _append_role_warnings(text=" ".join(parts), warnings=outcome.role_warnings)


def format_party_member_removed_message(*, result: RemovePartyMemberResult) -> str:
    """Formats confirmation text after removing a member from a party."""
    escaped_name = escape_discord_text(text=result.party.name, escape_brackets=True)
    parts: list[str] = [f"Removed <@{result.removed_user_id}> from **{escaped_name}** (`{result.party.alias}`)."]
    if result.became_empty:
        parts.append("The party is now empty.")
        if result.is_private and result.is_leaderless:
            parts.append(PRIVATE_EMPTY_PARTY_NOTICE)
    return _append_role_warnings(text=" ".join(parts), warnings=result.role_warnings)


def format_party_member_moved_message(*, outcome: MovePartyMemberOutcome) -> str:
    """Formats confirmation text after moving a member between parties (or adding if absent from source)."""
    if not outcome.removed_from_source:
        return format_party_members_added_message(
            outcome=AddPartyMembersOutcome(
                party=outcome.to_party,
                added_user_ids=(outcome.target_user_id,) if outcome.added_to_destination else (),
                skipped_user_ids=() if outcome.added_to_destination else (outcome.target_user_id,),
                role_warnings=outcome.role_warnings,
            )
        )

    escaped_from_name = escape_discord_text(text=outcome.from_party.name, escape_brackets=True)
    escaped_to_name = escape_discord_text(text=outcome.to_party.name, escape_brackets=True)
    if outcome.added_to_destination:
        parts = [
            f"Moved <@{outcome.target_user_id}> from **{escaped_from_name}** (`{outcome.from_party.alias}`) "
            f"to **{escaped_to_name}** (`{outcome.to_party.alias}`) as a permanent member."
        ]
    else:
        parts = [
            f"<@{outcome.target_user_id}> is already in **{escaped_to_name}** (`{outcome.to_party.alias}`), "
            f"so they were removed from **{escaped_from_name}** (`{outcome.from_party.alias}`)."
        ]

    if outcome.source_became_empty:
        parts.append(f"Party `{outcome.from_party.alias}` is now empty.")
        if outcome.source_is_private and outcome.source_is_leaderless:
            parts.append(
                f"Because `{outcome.from_party.alias}` is private, empty, and has no leaders, "
                f"{_PRIVATE_EMPTY_RECOVERY_SUFFIX}"
            )

    body = " ".join(parts)
    formatted_warnings = _format_move_role_warnings(
        warnings=outcome.role_warnings,
        from_alias=outcome.from_party.alias,
        to_alias=outcome.to_party.alias,
    )
    return body if formatted_warnings is None else f"{body}\n{formatted_warnings}"


def format_party_leaders_promoted_message(*, outcome: PromotePartyLeadersOutcome) -> str:
    """Formats confirmation text after promoting users to party leader."""
    escaped_name = escape_discord_text(text=outcome.party.name, escape_brackets=True)
    if not outcome.promoted_user_ids:
        skipped_mentions = format_english_list(items=[f"<@{uid}>" for uid in outcome.skipped_leader_ids])
        verb = "is" if len(outcome.skipped_leader_ids) == 1 else "are"
        return _append_role_warnings(
            text=f"{skipped_mentions} {verb} already party leader(s) of **{escaped_name}** (`{outcome.party.alias}`).",
            warnings=outcome.role_warnings,
        )

    promoted_mentions = format_english_list(items=[f"<@{uid}>" for uid in outcome.promoted_user_ids])
    parts: list[str] = [f"Promoted {promoted_mentions} to leader of **{escaped_name}** (`{outcome.party.alias}`)."]
    if outcome.skipped_leader_ids:
        skipped_mentions = format_english_list(items=[f"<@{uid}>" for uid in outcome.skipped_leader_ids])
        parts.append(f"(Already leader(s): {skipped_mentions}.)")
    return _append_role_warnings(text=" ".join(parts), warnings=outcome.role_warnings)


def format_party_leaders_demoted_message(*, outcome: DemotePartyLeadersOutcome) -> str:
    """Formats confirmation text after removing party leader status from users."""
    escaped_name = escape_discord_text(text=outcome.party.name, escape_brackets=True)
    if not outcome.demoted_user_ids:
        skipped_mentions = format_english_list(items=[f"<@{uid}>" for uid in outcome.skipped_non_leader_ids])
        verb = "is" if len(outcome.skipped_non_leader_ids) == 1 else "are"
        return _append_role_warnings(
            text=(
                f"{skipped_mentions} {verb} not currently party leader(s) of "
                f"**{escaped_name}** (`{outcome.party.alias}`)."
            ),
            warnings=outcome.role_warnings,
        )

    demoted_mentions = format_english_list(items=[f"<@{uid}>" for uid in outcome.demoted_user_ids])
    parts: list[str] = [f"Demoted {demoted_mentions} from leader of **{escaped_name}** (`{outcome.party.alias}`)."]
    if outcome.skipped_non_leader_ids:
        skipped_mentions = format_english_list(items=[f"<@{uid}>" for uid in outcome.skipped_non_leader_ids])
        parts.append(f"(Not leader(s): {skipped_mentions}.)")
    if outcome.became_leaderless:
        if outcome.party.access == PartyAccess.PRIVATE and not outcome.party.members:
            parts.append(PRIVATE_EMPTY_PARTY_NOTICE)
        else:
            parts.append(PARTY_BECAME_LEADERLESS_NOTICE)
    return _append_role_warnings(text=" ".join(parts), warnings=outcome.role_warnings)


def format_party_deleted_message(
    *,
    party: Party,
    role_warnings: Sequence[PartyRoleWarningCode] = (),
) -> str:
    """Formats confirmation text after deleting a party."""
    escaped_name = escape_discord_text(text=party.name, escape_brackets=True)
    return _append_role_warnings(
        text=f"Party **{escaped_name}** (`{party.alias}`) was deleted.",
        warnings=role_warnings,
    )


def build_party_notice_embed(
    *,
    description: str,
    embed_color: int = PARTY_EMBED_COLOR,
    title: str | None = None,
) -> discord.Embed:
    """Builds a themed Embed for party command confirmations and notices."""
    return discord.Embed(
        title=title,
        description=description,
        color=embed_color,
    )


def format_party_error_message(*, error: PartyError) -> str:
    """Formats a user-facing error message for expected party domain, validation, and permission rejections."""
    if not isinstance(error, PartyError):
        raise TypeError(f"Unsupported party error: {type(error).__name__}")

    if error.code is CommonErrorCode.GUILD_ONLY:
        if not isinstance(error.context, EmptyErrorContext):
            raise TypeError(f"Unsupported party error: {type(error).__name__} ({error.code!r})")
        return GUILD_ONLY_ERROR

    if isinstance(error.code, DurationErrorCode):
        if not isinstance(error.context, DurationErrorContext):
            raise TypeError(f"Unsupported party error: {type(error).__name__} ({error.code!r})")
        return format_duration_error(
            code=error.code,
            context=error.context,
            label="Temporary",
            examples="`30m`, `1h 30m`, or `2d`",
        )

    if not isinstance(error.code, PartyErrorCode) or not isinstance(error.context, PartyErrorContext):
        raise TypeError(f"Unsupported party error: {type(error).__name__} ({error.code!r})")

    ctx = error.context
    alias_placeholder = ctx.alias or "<alias>"
    match error.code:
        case PartyErrorCode.NAME_MISSING:
            return "Party name cannot be empty."
        case PartyErrorCode.NAME_TOO_LONG:
            max_len = ctx.limit if ctx.limit is not None else PARTY_NAME_MAX_LENGTH
            return f"Party name must be {max_len} characters or fewer."
        case PartyErrorCode.ALIAS_MISSING:
            max_len = ctx.limit if ctx.limit is not None else PARTY_ALIAS_MAX_LENGTH
            return f"Please provide a party alias (1-{max_len} characters: letters, numbers, `-`, or `_`)."
        case PartyErrorCode.ALIAS_INVALID_FORMAT:
            max_len = ctx.limit if ctx.limit is not None else PARTY_ALIAS_MAX_LENGTH
            safe_alias = format_code_preview(text=ctx.alias or "")
            return (
                f"Invalid party alias `{safe_alias}`. Aliases must be 1-{max_len} characters "
                "using only letters, numbers, `-`, or `_`."
            )
        case PartyErrorCode.ALIAS_RESERVED:
            safe_alias = format_code_preview(text=ctx.alias or "")
            return f"`{safe_alias}` is a reserved party command keyword and cannot be used as an alias."
        case PartyErrorCode.DESCRIPTION_TOO_LONG:
            max_len = ctx.limit if ctx.limit is not None else PARTY_DESCRIPTION_MAX_LENGTH
            return f"Party description must be {max_len} characters or fewer."
        case PartyErrorCode.BIO_TOO_LONG:
            max_len = ctx.limit if ctx.limit is not None else PARTY_BIO_MAX_LENGTH
            return f"Member bio must be {max_len} characters or fewer."
        case PartyErrorCode.PARSE_MISSING_ALIAS:
            if ctx.action == "move":
                return (
                    "Please provide both source and destination party aliases "
                    "(Usage: `party move @user <from_alias> <to_alias>`)."
                )
            return f"Please provide a party alias (Usage: `party {ctx.action} <alias>`)."
        case PartyErrorCode.PARSE_ALIAS_FIRST_USAGE:
            if ctx.action == "availability":
                verb = ctx.token or "availability"
                return f"Usage: `party <alias> {verb} [when]`"
            if ctx.action == "add":
                return "Usage: `party <alias> add [@user...]`"
            if ctx.action in {"promote", "demote"}:
                return f"Usage: `party <alias> {ctx.action} @user...`"
            if ctx.action == "remove":
                verb = ctx.token or "remove"
                return f"Usage: `party <alias> {verb} @user`"
            return f"Usage: `party <alias> {ctx.action}`"
        case PartyErrorCode.PARSE_UNEXPECTED_ARGS:
            if ctx.action == "move":
                return "Usage: `party move @user <from_alias> <to_alias>`"
            if ctx.alias is not None:
                return f"Usage: `party {ctx.alias} {ctx.action}`"
            if ctx.action in {"view", "join", "leave"}:
                return f"Usage: `party {ctx.action} <alias>`"
            return f"Usage: `party {ctx.action}`"
        case PartyErrorCode.PARSE_UNKNOWN_ACTION:
            safe_token = format_code_preview(text=ctx.token or "")
            return f"Unknown party action `{safe_token}` for `{alias_placeholder}`. Run `party help` for usage."
        case PartyErrorCode.PARSE_MISSING_TARGETS:
            if ctx.action == "move":
                return "Please mention a user to move (Usage: `party move @user <from_alias> <to_alias>`)."
            if ctx.action in {"add", "promote", "demote"}:
                return (
                    f"Please mention at least one user to {ctx.action} "
                    f"(Usage: `party {alias_placeholder} {ctx.action} @user...`)."
                )
            return f"Please mention a user (Usage: `party {alias_placeholder} {ctx.action} @user`)."
        case PartyErrorCode.PARSE_MULTIPLE_TARGETS:
            if ctx.action == "move":
                return "Please mention only one user (Usage: `party move @user <from_alias> <to_alias>`)."
            return f"Please mention only one user (Usage: `party {alias_placeholder} {ctx.action} @user`)."
        case PartyErrorCode.PARSE_TOO_MANY_TARGETS:
            default_max = PARTY_MAX_LEADERS if ctx.action in {"promote", "demote"} else PARTY_MAX_MEMBERS
            max_targets = ctx.limit or default_max
            return f"You can only {ctx.action} up to {max_targets} users at once."
        case PartyErrorCode.PARSE_ROLE_TARGET:
            target_phrase = "individual users" if ctx.action in {"add", "promote", "demote"} else "a user"
            return f"You cannot {ctx.action} a role! Please mention {target_phrase} instead."
        case PartyErrorCode.PARSE_MASS_MENTION_TARGET:
            target_phrase = "individual users" if ctx.action in {"add", "promote", "demote"} else "a user"
            return f"You cannot {ctx.action} `@everyone` or `@here`! Please mention {target_phrase} instead."
        case PartyErrorCode.PARSE_INVALID_TARGET_USAGE:
            if ctx.action == "move":
                return "Only a single `@user` mention is allowed (Usage: `party move @user <from_alias> <to_alias>`)."
            if ctx.action in {"add", "promote", "demote"}:
                return f"Only `@user` mentions are allowed (Usage: `party {alias_placeholder} {ctx.action} @user...`)."
            return f"Only a single `@user` mention is allowed (Usage: `party {alias_placeholder} {ctx.action} @user`)."
        case PartyErrorCode.MEMBER_NOT_FOUND:
            return f"Could not find server member <@{ctx.user_id}>."
        case PartyErrorCode.BOT_TARGET:
            target_label = "a system account" if ctx.is_system else "a bot"
            if ctx.action == "move":
                return f"You cannot move {target_label} between parties."
            return f"You cannot {ctx.action} {target_label} in a party."
        case PartyErrorCode.PARTY_NOT_FOUND:
            if ctx.alias is not None:
                safe_alias = format_code_preview(text=ctx.alias)
                return f"Could not find a party with alias `{safe_alias}`."
            return PARTY_NO_LONGER_EXISTS_ERROR
        case PartyErrorCode.ALREADY_EXISTS:
            safe_alias = format_code_preview(text=ctx.alias or "")
            return f"A party with alias `{safe_alias}` already exists in this server."
        case PartyErrorCode.PERMISSION_DENIED:
            if ctx.action == "move":
                if ctx.is_leaderless and ctx.alias is not None:
                    return (
                        f"Party `{ctx.alias}` currently has no leaders, so "
                        "only a server admin can move members into it."
                    )
                if ctx.alias is not None:
                    return f"Only a party leader or a server admin can move members into `{ctx.alias}`."
                return "Only a party leader or a server admin can move members into this party."
            if ctx.action == "channel":
                if ctx.is_leaderless and ctx.alias is not None:
                    return (
                        f"Party `{ctx.alias}` currently has no leaders, so "
                        "only a server admin can manage the channel for it."
                    )
                if ctx.alias is not None:
                    return f"Only a party leader or a server admin can manage the channel for `{ctx.alias}`."
                return "Only a party leader or a server admin can manage the channel for this party."
            if ctx.is_leaderless and ctx.alias is not None:
                return f"Party `{ctx.alias}` currently has no leaders, so only a server admin can {ctx.action} it."
            if ctx.alias is not None:
                return f"Only a party leader or a server admin can {ctx.action} `{ctx.alias}`."
            return f"Only a party leader or a server admin can {ctx.action} this party."
        case PartyErrorCode.PRIVATE_JOIN:
            return f"Party `{ctx.alias}` is private. Ask a party leader or a server admin to add you."
        case PartyErrorCode.ALREADY_MEMBER:
            return f"You are already a member of `{ctx.alias}`."
        case PartyErrorCode.NOT_MEMBER:
            return f"You are not a member of `{ctx.alias}`."
        case PartyErrorCode.TARGET_NOT_MEMBER:
            mentions = format_english_list(items=[f"<@{uid}>" for uid in ctx.user_ids])
            verb = "is" if len(ctx.user_ids) == 1 else "are"
            return f"{mentions} {verb} not a member of `{ctx.alias}`."
        case PartyErrorCode.SAME_PARTY:
            if ctx.alias is not None:
                return f"Source and destination parties must be different (`{ctx.alias}`)."
            return "Source and destination parties must be different."
        case PartyErrorCode.ROTATION_PARTY:
            safe_alias = format_code_preview(text=ctx.alias or "")
            channel_hint = f" in <#{ctx.channel_id}>" if ctx.channel_id else " in its bound channel"
            if ctx.action == "view":
                return f"`{safe_alias}` is a rotation, not a standard party. Use `/rotation view {safe_alias}` instead."
            if ctx.action == "availability":
                return (
                    f"`{safe_alias}` is a rotation, not a standard party. "
                    f"Use `/rotation availability`{channel_hint} instead."
                )
            if ctx.action in {"join", "leave", "edit", "promote", "demote"}:
                return (
                    f"`{safe_alias}` is a rotation, not a standard party. "
                    f"Use `/rotation {ctx.action}`{channel_hint} instead."
                )
            if ctx.action in {"add", "remove"}:
                return (
                    f"`{safe_alias}` is a rotation, not a standard party. "
                    f"Use `/rotation member {ctx.action}`{channel_hint} instead."
                )
            if ctx.action == "channel":
                return (
                    f"`{safe_alias}` is a rotation, not a standard party. "
                    f"Use `/rotation channel` with `{safe_alias}` instead."
                )
            if ctx.action == "delete":
                return (
                    f"`{safe_alias}` is a rotation, not a standard party. Use `/rotation delete {safe_alias}` instead."
                )
            return (
                f"`{safe_alias}` is a rotation, not a standard party. "
                f"Manage it with `/rotation` commands (for example `/rotation view {safe_alias}`)."
            )
        case PartyErrorCode.CAPACITY_REACHED:
            max_members = ctx.limit if ctx.limit is not None else PARTY_MAX_MEMBERS
            if ctx.alias is not None:
                return f"Party `{ctx.alias}` cannot exceed {max_members} members."
            return f"This party cannot exceed {max_members} members."
        case PartyErrorCode.LEADER_CAPACITY_REACHED:
            max_leaders = ctx.limit if ctx.limit is not None else PARTY_MAX_LEADERS
            return f"This party cannot exceed {max_leaders} leaders."
        case PartyErrorCode.CHANNEL_INVALID_TYPE:
            return "Only text channels, public threads, and private threads can be attached to a party."
        case PartyErrorCode.CHANNEL_ALREADY_ATTACHED:
            channel_label = f"<#{ctx.channel_id}>" if ctx.channel_id else "That channel"
            if ctx.conflict_alias:
                return (
                    f"{channel_label} is already attached to party `{ctx.conflict_alias}`. "
                    "Detach it there first or choose a different channel."
                )
            return f"{channel_label} is already attached to another party in this server."
        case _:
            assert_never(error.code)
