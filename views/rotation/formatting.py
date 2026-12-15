from collections.abc import Mapping, Sequence
from typing import Final, assert_never

import discord

from data.party.constants import (
    PARTY_ALIAS_MAX_LENGTH,
    PARTY_DESCRIPTION_MAX_LENGTH,
    PARTY_MAX_LEADERS,
    PARTY_MAX_MEMBERS,
    PARTY_NAME_MAX_LENGTH,
    PartyAccess,
    PartyKind,
)
from data.rotation.constants import (
    DEFAULT_ROTATION_MEMBERS_PAGE_SIZE,
    DEFAULT_ROTATION_PAGE_SIZE,
    RotationStatus,
)
from data.rotation.models import Rotation
from data.rotation.types import (
    RotationListEntry,
    RotationListPage,
    RotationMembersPage,
    RotationSummary,
    RotationTeamSummary,
)
from data.server_config.constants import DEFAULT_EMBED_COLOR
from services.errors import CommonErrorCode, EmptyErrorContext
from services.party.types import PartyRoleWarningCode
from services.rotation.errors import RotationError, RotationErrorCode, RotationErrorContext
from services.rotation.types import (
    AddRotationMembersOutcome,
    DemoteRotationLeadersOutcome,
    EditRotationResult,
    JoinRotationResult,
    LeaveRotationResult,
    PromoteRotationLeadersOutcome,
    RemoveRotationMemberOutcome,
    RotationPrerequisiteFailure,
    RotationRosterMemberEntry,
    UpdateRotationChannelResult,
)
from utils.constants import GUILD_ONLY_ERROR
from utils.text import (
    escape_discord_text,
    format_code_preview,
    format_english_list,
)
from views.party.formatting import (
    format_party_pagination_footer,
    format_party_profile_link,
    format_party_title,
)

ROTATION_EMBED_COLOR: Final[int] = DEFAULT_EMBED_COLOR.hex_value
ROTATION_VIEW_TIMEOUT_SECONDS: Final[float] = 300.0
ROTATION_DELETE_TIMEOUT_SECONDS: Final[float] = 60.0
ROTATION_MODAL_TIMEOUT_SECONDS: Final[float] = 300.0
ROTATION_PAGE_SIZE: Final[int] = DEFAULT_ROTATION_PAGE_SIZE
ROTATION_MEMBERS_PAGE_SIZE: Final[int] = DEFAULT_ROTATION_MEMBERS_PAGE_SIZE

ROTATION_NO_LONGER_EXISTS_ERROR: Final[str] = "This rotation no longer exists."
LEADERLESS_ROTATION_NOTICE: Final[str] = "This rotation currently has no leaders."
ROTATION_BECAME_LEADERLESS_NOTICE: Final[str] = (
    "This rotation now has no leaders. Server admins retain full management permissions and can promote a new leader."
)

_ROTATION_ROLE_WARNING_MESSAGES: Final[dict[PartyRoleWarningCode, str]] = {
    "role_create_missing_permissions": (
        "Could not create a Discord role for this rotation because I am missing the **Manage Roles** permission."
    ),
    "role_create_failed": "Could not create a Discord role for this rotation due to a Discord API error.",
    "divider_role_missing": (
        "Created the rotation role at the default position because the configured party divider role no longer exists."
    ),
    "divider_role_above_bot": (
        "Created the rotation role at the default position because the configured party divider role is at or above "
        "my highest role."
    ),
    "role_position_failed": (
        "Created the rotation role, but could not position it under the configured party divider role."
    ),
    "role_assign_missing_permissions": (
        "Could not assign the rotation role because I am missing **Manage Roles** "
        "or the role is at/above my highest role."
    ),
    "role_assign_failed": "Could not assign the rotation role due to a Discord API error.",
    "role_unassign_missing_permissions": (
        "Could not remove the rotation role because I am missing **Manage Roles** "
        "or the role is at/above my highest role."
    ),
    "role_unassign_failed": "Could not remove the rotation role due to a Discord API error.",
    "expired_role_unassign_missing_permissions": (
        "Could not remove the rotation role from expired temporary member(s) because I am missing **Manage Roles** "
        "or the role is at/above my highest role."
    ),
    "expired_role_unassign_failed": (
        "Could not remove the rotation role from expired temporary member(s) due to a Discord API error."
    ),
    "role_rename_missing_permissions": (
        "Could not rename the rotation role because I am missing **Manage Roles** "
        "or the role is at/above my highest role."
    ),
    "role_rename_failed": "Could not rename the rotation role due to a Discord API error.",
    "role_delete_missing_permissions": (
        "Could not delete the rotation role because I am missing **Manage Roles** "
        "or the role is at/above my highest role."
    ),
    "role_delete_failed": "Could not delete the rotation role due to a Discord API error.",
    "role_missing": "This rotation's Discord role no longer exists in the server.",
}

_PERMISSION_LABELS: Final[dict[str, str]] = {
    "view_channel": "View Channel",
    "send_messages": "Send Messages",
    "send_messages_in_threads": "Send Messages in Threads",
}


def format_rotation_role_warnings(*, warnings: Sequence[PartyRoleWarningCode]) -> str | None:
    """Formats deduplicated user-facing warning lines for rotation role sync failures."""
    deduped = tuple(dict.fromkeys(warnings))
    if not deduped:
        return None
    return "\n".join(_ROTATION_ROLE_WARNING_MESSAGES[code] for code in deduped)


def _append_role_warnings(*, text: str, warnings: Sequence[PartyRoleWarningCode]) -> str:
    formatted_warnings = format_rotation_role_warnings(warnings=warnings)
    if formatted_warnings is None:
        return text
    return f"{text}\n{formatted_warnings}"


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


def format_rotation_pagination_footer(
    *,
    page: int,
    total_pages: int,
    total_count: int,
    singular: str,
    plural: str,
) -> str:
    """Formats the compact `-# Page X of Y` footer line for paginated rotation LayoutViews."""
    return format_party_pagination_footer(
        page=page,
        total_pages=total_pages,
        total_count=total_count,
        singular=singular,
        plural=plural,
    )


def format_rotation_prerequisite_failure(
    *,
    failure: RotationPrerequisiteFailure,
    for_self: bool = True,
) -> str:
    """Formats one missing roster prerequisite either for the caller (`for_self=True`) or a third party."""
    match failure:
        case RotationPrerequisiteFailure.MISSING_TIMEZONE:
            if for_self:
                return "Set your personal timezone with `/settings timezone`."
            return "missing timezone (`/settings timezone`)"
        case RotationPrerequisiteFailure.MISSING_CHARACTER:
            if for_self:
                return "Register at least 1 character with `/characters add`."
            return "no registered character (`/characters add`)"
        case RotationPrerequisiteFailure.AVAILABILITY_PAUSED:
            if for_self:
                return "Unpause your availability with `/availability pause` (or `/availability edit`)."
            return "availability paused"
        case RotationPrerequisiteFailure.MISSING_AVAILABILITY:
            if for_self:
                return "Configure active hours with `/availability edit` or `/availability special`."
            return "no active availability (`/availability edit` or `/availability special`)"
        case _:
            assert_never(failure)


def format_rotation_missing_permissions(*, permissions: Sequence[str]) -> str:
    """Formats Discord permission names into a readable English list."""
    labels = [_PERMISSION_LABELS.get(perm, perm.replace("_", " ").title()) for perm in dict.fromkeys(permissions)]
    return format_english_list(items=labels)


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


def format_rotation_created_message(
    *,
    rotation: Rotation,
    role_warnings: Sequence[PartyRoleWarningCode] = (),
) -> str:
    """Formats confirmation text after creating a rotation."""
    escaped_name = escape_discord_text(text=rotation.party.name, escape_brackets=True)
    return _append_role_warnings(
        text=f"Created rotation **{escaped_name}** (`{rotation.party.alias}`).",
        warnings=role_warnings,
    )


def format_rotation_display_update_failed_message(*, confirmation: str, changed: bool = True) -> str:
    """Appends a notice that the submission succeeded even though the display could not be updated."""
    suffix = (
        "The change succeeded, but the display could not be updated."
        if changed
        else "The display could not be updated."
    )
    return f"{confirmation}\n{suffix}"


def format_rotation_edited_message(*, result: EditRotationResult) -> str:
    """Formats confirmation text after editing a rotation's metadata."""
    rotation = result.rotation
    previous = result.previous
    escaped_name = escape_discord_text(text=rotation.party.name, escape_brackets=True)
    alias_note = f" (renamed from `{previous.party.alias}`)" if previous.party.alias != rotation.party.alias else ""
    access_label = format_rotation_access_label(access=rotation.party.access)
    desc_line = (
        f"\n**Description:** {escape_discord_text(text=rotation.party.description, escape_brackets=True)}"
        if rotation.party.description
        else ""
    )
    return _append_role_warnings(
        text=f"Updated rotation **{escaped_name}** (`{rotation.party.alias}`){alias_note}: {access_label}.{desc_line}",
        warnings=result.role_warnings,
    )


def format_rotation_channel_updated_message(*, result: UpdateRotationChannelResult) -> str:
    """Formats confirmation text after moving a rotation's bound channel."""
    escaped_name = escape_discord_text(text=result.rotation.party.name, escape_brackets=True)
    if not result.changed:
        return (
            f"Rotation **{escaped_name}** (`{result.rotation.party.alias}`) "
            f"is already bound to <#{result.rotation.party.channel_id}>."
        )
    return (
        f"Moved rotation **{escaped_name}** (`{result.rotation.party.alias}`) "
        f"from <#{result.previous_channel_id}> to <#{result.rotation.party.channel_id}>."
    )


def format_rotation_deleted_message(
    *,
    rotation: Rotation,
    role_warnings: Sequence[PartyRoleWarningCode] = (),
) -> str:
    """Formats confirmation text after deleting a rotation."""
    escaped_name = escape_discord_text(text=rotation.party.name, escape_brackets=True)
    return _append_role_warnings(
        text=f"Rotation **{escaped_name}** (`{rotation.party.alias}`) was deleted.",
        warnings=role_warnings,
    )


def format_rotation_joined_message(*, result: JoinRotationResult) -> str:
    """Formats ephemeral confirmation text after joining a rotation, naming the active first character."""
    escaped_name = escape_discord_text(text=result.rotation.party.name, escape_brackets=True)
    escaped_char = escape_discord_text(text=result.active_character_name, escape_brackets=True)
    return _append_role_warnings(
        text=(
            f"Joined rotation **{escaped_name}** (`{result.rotation.party.alias}`) "
            f"with active character **{escaped_char}**."
        ),
        warnings=result.role_warnings,
    )


def format_rotation_left_message(*, result: LeaveRotationResult) -> str:
    """Formats ephemeral confirmation text after leaving a rotation roster."""
    escaped_name = escape_discord_text(text=result.rotation.party.name, escape_brackets=True)
    parts: list[str] = [f"You left rotation **{escaped_name}** (`{result.rotation.party.alias}`)."]
    if result.vacated_shifts:
        shift_count = len(result.vacated_shifts)
        shift_noun = "shift" if shift_count == 1 else "shifts"
        parts.append(f"Vacated {shift_count} scheduled {shift_noun}.")
    return _append_role_warnings(text=" ".join(parts), warnings=result.role_warnings)


def format_rotation_members_added_message(*, outcome: AddRotationMembersOutcome) -> str:
    """Formats ephemeral summary text after single or batch roster additions, including skipped targets."""
    escaped_name = escape_discord_text(text=outcome.rotation.party.name, escape_brackets=True)
    lines: list[str] = []

    # Step 1: Summarize newly added members and their active first characters.
    if outcome.added_user_ids:
        added_parts: list[str] = []
        for uid in outcome.added_user_ids:
            char_name = outcome.active_character_names.get(uid)
            if char_name:
                escaped_char = escape_discord_text(text=char_name, escape_brackets=True)
                added_parts.append(f"<@{uid}> (**{escaped_char}**)")
            else:
                added_parts.append(f"<@{uid}>")
        added_list = format_english_list(items=added_parts)
        lines.append(f"Added {added_list} to **{escaped_name}** (`{outcome.rotation.party.alias}`).")
    elif outcome.already_member_user_ids and not outcome.ineligible_members:
        already_list = format_english_list(items=[f"<@{uid}>" for uid in outcome.already_member_user_ids])
        verb = "is" if len(outcome.already_member_user_ids) == 1 else "are"
        lines.append(
            f"{already_list} {verb} already on the roster of **{escaped_name}** (`{outcome.rotation.party.alias}`)."
        )
        return _append_role_warnings(text="\n".join(lines), warnings=outcome.role_warnings)
    else:
        lines.append(f"No members were added to **{escaped_name}** (`{outcome.rotation.party.alias}`).")

    # Step 2: Report any targets who were already on the roster.
    if outcome.already_member_user_ids:
        already_list = format_english_list(items=[f"<@{uid}>" for uid in outcome.already_member_user_ids])
        lines.append(f"Already on roster: {already_list}.")

    # Step 3: Report any targets skipped due to missing prerequisites, listing each missing item.
    if outcome.ineligible_members:
        skipped_rows: list[str] = []
        for skipped in outcome.ineligible_members:
            reasons = format_english_list(
                items=[
                    format_rotation_prerequisite_failure(failure=failure, for_self=False)
                    for failure in skipped.missing_prerequisites
                ]
            )
            skipped_rows.append(f"• <@{skipped.user_id}>: {reasons}")
        lines.append("Skipped (missing prerequisites):\n" + "\n".join(skipped_rows))

    return _append_role_warnings(text="\n".join(lines), warnings=outcome.role_warnings)


def format_rotation_member_removed_message(*, outcome: RemoveRotationMemberOutcome) -> str:
    """Formats ephemeral confirmation text after removing a member from a rotation roster."""
    escaped_name = escape_discord_text(text=outcome.rotation.party.name, escape_brackets=True)
    parts: list[str] = [
        f"Removed <@{outcome.removed_user_id}> from **{escaped_name}** (`{outcome.rotation.party.alias}`)."
    ]
    if outcome.vacated_shifts:
        shift_count = len(outcome.vacated_shifts)
        shift_noun = "shift" if shift_count == 1 else "shifts"
        parts.append(f"Vacated {shift_count} scheduled {shift_noun}.")
    return _append_role_warnings(text=" ".join(parts), warnings=outcome.role_warnings)


def format_rotation_leaders_promoted_message(*, outcome: PromoteRotationLeadersOutcome) -> str:
    """Formats ephemeral confirmation text after promoting members to rotation leader."""
    escaped_name = escape_discord_text(text=outcome.rotation.party.name, escape_brackets=True)
    if not outcome.promoted_user_ids:
        skipped_mentions = format_english_list(items=[f"<@{uid}>" for uid in outcome.skipped_leader_ids])
        verb = "is" if len(outcome.skipped_leader_ids) == 1 else "are"
        return (
            f"{skipped_mentions} {verb} already rotation leader(s) of "
            f"**{escaped_name}** (`{outcome.rotation.party.alias}`)."
        )

    promoted_mentions = format_english_list(items=[f"<@{uid}>" for uid in outcome.promoted_user_ids])
    parts: list[str] = [
        f"Promoted {promoted_mentions} to leader of **{escaped_name}** (`{outcome.rotation.party.alias}`)."
    ]
    if outcome.skipped_leader_ids:
        skipped_mentions = format_english_list(items=[f"<@{uid}>" for uid in outcome.skipped_leader_ids])
        parts.append(f"(Already leader(s): {skipped_mentions}.)")
    return " ".join(parts)


def format_rotation_leaders_demoted_message(*, outcome: DemoteRotationLeadersOutcome) -> str:
    """Formats ephemeral confirmation text after removing rotation leader status."""
    escaped_name = escape_discord_text(text=outcome.rotation.party.name, escape_brackets=True)
    if not outcome.demoted_user_ids:
        skipped_mentions = format_english_list(items=[f"<@{uid}>" for uid in outcome.skipped_non_leader_ids])
        verb = "is" if len(outcome.skipped_non_leader_ids) == 1 else "are"
        return (
            f"{skipped_mentions} {verb} not currently rotation leader(s) of "
            f"**{escaped_name}** (`{outcome.rotation.party.alias}`)."
        )

    demoted_mentions = format_english_list(items=[f"<@{uid}>" for uid in outcome.demoted_user_ids])
    parts: list[str] = [
        f"Demoted {demoted_mentions} from leader of **{escaped_name}** (`{outcome.rotation.party.alias}`)."
    ]
    if outcome.skipped_non_leader_ids:
        skipped_mentions = format_english_list(items=[f"<@{uid}>" for uid in outcome.skipped_non_leader_ids])
        parts.append(f"(Not leader(s): {skipped_mentions}.)")
    if outcome.became_leaderless:
        parts.append(ROTATION_BECAME_LEADERLESS_NOTICE)
    return " ".join(parts)


def build_rotation_notice_embed(
    *,
    description: str,
    embed_color: int = ROTATION_EMBED_COLOR,
    title: str | None = None,
) -> discord.Embed:
    """Builds a themed Embed for rotation command confirmations and notices."""
    return discord.Embed(
        title=title,
        description=description,
        color=embed_color,
    )


def format_rotation_error_message(*, error: RotationError) -> str:
    """Formats a user-facing error message for rotation domain, validation, channel, and permission errors."""
    if not isinstance(error, RotationError):
        raise TypeError(f"Unsupported rotation error: {type(error).__name__}")

    if error.code is CommonErrorCode.GUILD_ONLY:
        if not isinstance(error.context, EmptyErrorContext):
            raise TypeError(f"Unsupported rotation error: {type(error).__name__} ({error.code!r})")
        return GUILD_ONLY_ERROR

    if not isinstance(error.code, RotationErrorCode) or not isinstance(error.context, RotationErrorContext):
        raise TypeError(f"Unsupported rotation error: {type(error).__name__} ({error.code!r})")

    ctx = error.context
    match error.code:
        case RotationErrorCode.NAME_MISSING:
            return "Rotation name cannot be empty."
        case RotationErrorCode.NAME_TOO_LONG:
            max_len = ctx.limit if ctx.limit is not None else PARTY_NAME_MAX_LENGTH
            return f"Rotation name must be {max_len} characters or fewer."
        case RotationErrorCode.ALIAS_MISSING:
            max_len = ctx.limit if ctx.limit is not None else PARTY_ALIAS_MAX_LENGTH
            return f"Please provide a rotation alias (1-{max_len} characters: letters, numbers, `-`, or `_`)."
        case RotationErrorCode.ALIAS_INVALID_FORMAT:
            max_len = ctx.limit if ctx.limit is not None else PARTY_ALIAS_MAX_LENGTH
            safe_alias = format_code_preview(text=ctx.alias or "")
            return (
                f"Invalid rotation alias `{safe_alias}`. Aliases must be 1-{max_len} characters "
                "using only letters, numbers, `-`, or `_`."
            )
        case RotationErrorCode.ALIAS_RESERVED:
            safe_alias = format_code_preview(text=ctx.alias or "")
            return f"`{safe_alias}` is a reserved keyword and cannot be used as a rotation alias."
        case RotationErrorCode.DESCRIPTION_TOO_LONG:
            max_len = ctx.limit if ctx.limit is not None else PARTY_DESCRIPTION_MAX_LENGTH
            return f"Rotation description must be {max_len} characters or fewer."
        case RotationErrorCode.CHANNEL_INVALID_TYPE:
            return "Only text channels, public threads, and private threads in this server can be bound to a rotation."
        case RotationErrorCode.CHANNEL_NOT_FOUND:
            channel_label = f"<#{ctx.channel_id}>" if ctx.channel_id else "That channel"
            return f"{channel_label} could not be found or is no longer accessible."
        case RotationErrorCode.CHANNEL_LOCKED:
            channel_label = f"<#{ctx.channel_id}>" if ctx.channel_id else "That thread"
            return f"{channel_label} is locked. Unlock the thread or choose a different channel."
        case RotationErrorCode.CHANNEL_MISSING_PERMISSIONS:
            channel_label = f"<#{ctx.channel_id}>" if ctx.channel_id else "that channel"
            if ctx.missing_permissions:
                perms_text = format_rotation_missing_permissions(permissions=ctx.missing_permissions)
                return f"I am missing required permissions in {channel_label}: **{perms_text}**."
            return f"I am missing required permissions to view or send messages in {channel_label}."
        case RotationErrorCode.CHANNEL_ALREADY_BOUND:
            channel_label = f"<#{ctx.channel_id}>" if ctx.channel_id else "That channel"
            if ctx.conflict_party_kind is PartyKind.ROTATION:
                if ctx.conflict_alias:
                    return (
                        f"{channel_label} is already bound to rotation `{ctx.conflict_alias}`. "
                        "Use `/rotation channel` to move it or choose a different channel."
                    )
                return f"{channel_label} is already bound to another rotation in this server."
            if ctx.conflict_party_kind is PartyKind.STANDARD:
                if ctx.conflict_alias:
                    return (
                        f"{channel_label} is already attached to standard party `{ctx.conflict_alias}`. "
                        "Detach it there first or choose a different channel."
                    )
                return f"{channel_label} is already attached to a standard party in this server."
            if ctx.conflict_alias:
                return f"{channel_label} is already in use by `{ctx.conflict_alias}`."
            return f"{channel_label} is already bound in this server."
        case RotationErrorCode.CHANNEL_NOT_BOUND:
            return (
                "This channel is not bound to a rotation. Run `/rotation list` to see all rotations and their channels."
            )
        case RotationErrorCode.ROTATION_NOT_FOUND:
            if ctx.alias is not None:
                safe_alias = format_code_preview(text=ctx.alias)
                return f"Could not find a rotation with alias `{safe_alias}`."
            return ROTATION_NO_LONGER_EXISTS_ERROR
        case RotationErrorCode.MEMBER_NOT_FOUND:
            return f"Could not find server member <@{ctx.user_id}>."
        case RotationErrorCode.PERMISSION_DENIED:
            action_labels: dict[str, str] = {
                "edit": "edit",
                "promote": "promote leaders in",
                "demote": "demote leaders in",
                "member_add": "add roster members to",
                "member_remove": "remove roster members from",
            }
            action_phrase = action_labels.get(ctx.action or "", ctx.action or "manage")
            if ctx.is_leaderless and ctx.alias is not None:
                return (
                    f"Rotation `{ctx.alias}` currently has no leaders, so only a server admin can {action_phrase} it."
                )
            if ctx.alias is not None:
                return f"Only a rotation leader or a server admin can {action_phrase} `{ctx.alias}`."
            return f"Only a rotation leader or a server admin can {action_phrase} this rotation."
        case RotationErrorCode.PRIVATE_JOIN:
            return f"Rotation `{ctx.alias}` is private. Ask a rotation leader or a server admin to add you."
        case RotationErrorCode.ALREADY_EXISTS:
            safe_alias = format_code_preview(text=ctx.alias or "")
            return f"A rotation or party with alias `{safe_alias}` already exists in this server."
        case RotationErrorCode.ALREADY_MEMBER:
            return f"You are already on the roster of `{ctx.alias}`."
        case RotationErrorCode.CAPACITY_REACHED:
            max_members = ctx.limit if ctx.limit is not None else PARTY_MAX_MEMBERS
            if ctx.alias is not None:
                return f"Rotation `{ctx.alias}` cannot exceed {max_members} roster members."
            return f"This rotation cannot exceed {max_members} roster members."
        case RotationErrorCode.LEADER_CAPACITY_REACHED:
            max_leaders = ctx.limit if ctx.limit is not None else PARTY_MAX_LEADERS
            return f"This rotation cannot exceed {max_leaders} leaders."
        case RotationErrorCode.BOT_TARGET:
            target_label = "a system account" if ctx.is_system else "a bot"
            return f"You cannot include {target_label} in a rotation."
        case RotationErrorCode.NOT_MEMBER:
            return f"You are not on the roster of `{ctx.alias}`."
        case RotationErrorCode.TARGET_NOT_MEMBER:
            mentions = format_english_list(items=[f"<@{uid}>" for uid in ctx.user_ids])
            verb = "is" if len(ctx.user_ids) == 1 else "are"
            return f"{mentions} {verb} not on the roster of `{ctx.alias}`."
        case RotationErrorCode.PREREQUISITES_NOT_MET:
            items = "\n".join(
                f"• {format_rotation_prerequisite_failure(failure=failure, for_self=True)}"
                for failure in ctx.missing_prerequisites
            )
            return f"You must complete these prerequisites before joining `{ctx.alias}`:\n{items}"
        case _:
            assert_never(error.code)


def format_rotation_validation_errors(*, errors: Sequence[RotationError]) -> str:
    """Formats one or more validation `RotationError`s into a single ephemeral notice."""
    if not errors:
        raise ValueError("errors must contain at least one RotationError")
    if len(errors) == 1:
        return format_rotation_error_message(error=errors[0])
    lines = [f"• {format_rotation_error_message(error=err)}" for err in errors]
    return "Please fix the following issues:\n" + "\n".join(lines)
