from collections.abc import Sequence
from typing import Final, assert_never

from data.party.constants import (
    PARTY_ALIAS_MAX_LENGTH,
    PARTY_DESCRIPTION_MAX_LENGTH,
    PARTY_MAX_LEADERS,
    PARTY_MAX_MEMBERS,
    PARTY_NAME_MAX_LENGTH,
    PartyKind,
)
from data.rotation.constants import (
    MAX_ROTATION_TEAMS,
    MAX_SLOT_PRIORITIES,
    MAX_TEAM_SLOTS,
    ROTATION_SLOT_NAME_MAX_LENGTH,
    ROTATION_TEAM_NAME_MAX_LENGTH,
)
from services.errors import CommonErrorCode, EmptyErrorContext
from services.party.types import PartyRoleWarningCode
from services.rotation.errors import (
    RotationError,
    RotationErrorCode,
    RotationErrorContext,
    RotationShiftDurationReason,
)
from services.rotation.types import RotationPrerequisiteFailure
from utils.constants import GUILD_ONLY_ERROR
from utils.text import escape_discord_text, format_code_preview, format_discord_timestamp, format_english_list
from views.rotation.formatting.common import ROTATION_NO_LONGER_EXISTS_ERROR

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


def _format_invalid_shift_duration_error(
    *,
    reason: RotationShiftDurationReason | None,
    raw_value: str | None,
) -> str:
    """Formats a user-facing validation error for shift duration strings."""
    examples = "Use 30-minute increments from `30m` to `18h` (for example `30m`, `2h`, `1h 30m`, or `2.5h`)."
    if reason is None:
        return f"Invalid shift duration. {examples}"

    preview = format_code_preview(text=raw_value) if raw_value else None
    match reason:
        case RotationShiftDurationReason.MISSING:
            return f"Please provide a shift duration. {examples}"
        case RotationShiftDurationReason.MISSING_UNIT:
            if preview:
                return f"`{preview}` is missing a time unit. {examples}"
            return f"Shift duration is missing a time unit. {examples}"
        case RotationShiftDurationReason.UNPARSEABLE:
            if preview:
                return f"Could not understand shift duration `{preview}`. {examples}"
            return f"Could not understand that shift duration. {examples}"
        case RotationShiftDurationReason.NON_POSITIVE:
            return f"Shift duration must be greater than 0. {examples}"
        case RotationShiftDurationReason.TOO_SHORT:
            return "Shift duration must be at least **30m** (`30m` to `18h` in 30-minute increments)."
        case RotationShiftDurationReason.TOO_LONG:
            return "Shift duration cannot exceed **18h** (`30m` to `18h` in 30-minute increments)."
        case RotationShiftDurationReason.INVALID_INCREMENT:
            if preview:
                return (
                    f"`{preview}` must be a multiple of **30m** "
                    "(for example `30m`, `1h`, `1h 30m`, or `2h`, up to `18h`)."
                )
            return "Shift duration must be a multiple of **30m** (`30m` to `18h`)."
        case _:
            assert_never(reason)


def _format_slot_in_team_label(
    *,
    slot_name: str | None,
    team_name: str | None,
    fallback: str,
) -> str:
    """Formats an escaped bold slot name with an optional team qualifier."""
    escaped_slot = escape_discord_text(text=slot_name or fallback, escape_brackets=True)
    if team_name:
        escaped_team = escape_discord_text(text=team_name, escape_brackets=True)
        return f"**{escaped_slot}** in team **{escaped_team}**"
    return f"**{escaped_slot}**"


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
                "team_add": "add teams to",
                "team_rename": "rename teams in",
                "team_delete": "delete teams from",
                "slot_add": "add slots to",
                "slot_rename": "rename slots in",
                "slot_delete": "delete slots from",
                "slot_priority": "manage slot priorities in",
                "slot_assign": "assign slots in",
                "slot_unassign": "unassign slots in",
                "slot_swap": "swap slots in",
                "start": "start",
                "stop": "stop",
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
        case RotationErrorCode.TEAM_NAME_MISSING:
            return "Team name cannot be empty."
        case RotationErrorCode.TEAM_NAME_TOO_LONG:
            max_len = ctx.limit if ctx.limit is not None else ROTATION_TEAM_NAME_MAX_LENGTH
            return f"Team name must be {max_len} characters or fewer."
        case RotationErrorCode.SLOT_NAME_MISSING:
            return "Slot name cannot be empty."
        case RotationErrorCode.SLOT_NAME_TOO_LONG:
            max_len = ctx.limit if ctx.limit is not None else ROTATION_SLOT_NAME_MAX_LENGTH
            return f"Slot name must be {max_len} characters or fewer."
        case RotationErrorCode.TEAM_NOT_FOUND:
            if ctx.team_name:
                escaped_team = escape_discord_text(text=ctx.team_name, escape_brackets=True)
                return f"Could not find team **{escaped_team}** in this rotation."
            return "Could not find that team in this rotation."
        case RotationErrorCode.SLOT_NOT_FOUND:
            if ctx.slot_name and ctx.team_name:
                escaped_slot = escape_discord_text(text=ctx.slot_name, escape_brackets=True)
                escaped_team = escape_discord_text(text=ctx.team_name, escape_brackets=True)
                return f"Could not find slot **{escaped_slot}** in team **{escaped_team}**."
            if ctx.slot_name:
                escaped_slot = escape_discord_text(text=ctx.slot_name, escape_brackets=True)
                return f"Could not find slot **{escaped_slot}** in this rotation."
            return "Could not find that slot in this rotation."
        case RotationErrorCode.SLOT_AMBIGUOUS:
            escaped_slot = escape_discord_text(text=ctx.slot_name or "that slot", escape_brackets=True)
            teams_list = format_english_list(
                items=[
                    f"**{escape_discord_text(text=name, escape_brackets=True)}**" for name in ctx.matching_team_names
                ]
            )
            return (
                f"Slot **{escaped_slot}** exists on multiple teams ({teams_list}). "
                "Choose a suggestion from autocomplete, specify `team:`, or use `<team>:<slot>`."
            )
        case RotationErrorCode.SLOT_TEAM_MISMATCH:
            if ctx.slot_name and ctx.team_name:
                escaped_slot = escape_discord_text(text=ctx.slot_name, escape_brackets=True)
                escaped_team = escape_discord_text(text=ctx.team_name, escape_brackets=True)
                return f"Slot **{escaped_slot}** does not belong to team **{escaped_team}**."
            return "That slot does not belong to the selected team."
        case RotationErrorCode.NO_TEAMS_CONFIGURED:
            return "This rotation has no teams configured yet. Add one first with `/rotation team add`."
        case RotationErrorCode.TEAM_REQUIRED_MULTI_TEAM:
            if ctx.available_team_names:
                teams_list = format_english_list(
                    items=[
                        f"**{escape_discord_text(text=name, escape_brackets=True)}**"
                        for name in ctx.available_team_names
                    ]
                )
                return (
                    f"This rotation has multiple teams ({teams_list}). "
                    "Please specify `team` (or pick from `team` autocomplete)."
                )
            return "This rotation has multiple teams. Please specify `team` (or pick from `team` autocomplete)."
        case RotationErrorCode.TEAM_ALREADY_EXISTS:
            escaped_team = escape_discord_text(text=ctx.team_name or "", escape_brackets=True)
            return f"A team named **{escaped_team}** already exists in this rotation."
        case RotationErrorCode.TEAM_CAPACITY_REACHED:
            max_teams = ctx.limit if ctx.limit is not None else MAX_ROTATION_TEAMS
            return f"This rotation cannot exceed {max_teams} teams."
        case RotationErrorCode.SLOT_ALREADY_EXISTS:
            escaped_slot = escape_discord_text(text=ctx.slot_name or "", escape_brackets=True)
            if ctx.team_name:
                escaped_team = escape_discord_text(text=ctx.team_name, escape_brackets=True)
                return f"A slot named **{escaped_slot}** already exists in team **{escaped_team}**."
            return f"A slot named **{escaped_slot}** already exists in that team."
        case RotationErrorCode.SLOT_CAPACITY_REACHED:
            max_slots = ctx.limit if ctx.limit is not None else MAX_TEAM_SLOTS
            if ctx.team_name:
                escaped_team = escape_discord_text(text=ctx.team_name, escape_brackets=True)
                return f"Team **{escaped_team}** cannot exceed {max_slots} slots."
            return f"Each team cannot exceed {max_slots} slots."
        case RotationErrorCode.PRIORITY_CAPACITY_REACHED:
            max_priorities = ctx.limit if ctx.limit is not None else MAX_SLOT_PRIORITIES
            if ctx.slot_name:
                escaped_slot = escape_discord_text(text=ctx.slot_name, escape_brackets=True)
                return f"Slot **{escaped_slot}** cannot exceed {max_priorities} priority members."
            return f"A slot cannot exceed {max_priorities} priority members."
        case RotationErrorCode.LAST_SLOTTED_TEAM_RUNNING:
            return (
                "Cannot remove the last team with slots while the rotation is running. "
                "Add slots to another team first or run `/rotation stop`."
            )
        case RotationErrorCode.LAST_SLOT_RUNNING:
            return (
                "Cannot remove the last slot while the rotation is running. "
                "Add another slot first or run `/rotation stop`."
            )
        case RotationErrorCode.PRIORITY_NOT_ROSTER_MEMBER:
            mentions = format_english_list(items=[f"<@{uid}>" for uid in ctx.user_ids])
            verb = "is" if len(ctx.user_ids) == 1 else "are"
            return (
                f"{mentions} {verb} not on this rotation's permanent roster. "
                "Add them with `/rotation member add` first."
            )
        case RotationErrorCode.ALREADY_RUNNING:
            if ctx.alias is not None:
                return f"Rotation `{ctx.alias}` is already running."
            return "This rotation is already running."
        case RotationErrorCode.ALREADY_STOPPED:
            if ctx.alias is not None:
                return f"Rotation `{ctx.alias}` is already stopped."
            return "This rotation is already stopped."
        case RotationErrorCode.NO_SLOTS_CONFIGURED:
            if ctx.alias is not None:
                return (
                    f"Rotation `{ctx.alias}` has no slots configured yet. "
                    "Add at least 1 slot first with `/rotation slot add`."
                )
            return "This rotation has no slots configured yet. Add at least 1 slot first with `/rotation slot add`."
        case RotationErrorCode.INVALID_SHIFT_DURATION:
            return _format_invalid_shift_duration_error(
                reason=ctx.duration_reason,
                raw_value=ctx.raw_value,
            )
        case RotationErrorCode.STOPPED_WHEN_NOT_ALLOWED:
            if ctx.action == "slot_unassign":
                return (
                    "This rotation is currently stopped, so you can only unassign slots immediately. "
                    "Omit `when` (or use `now`) to clear the assignment, or start the rotation first with "
                    "`/rotation start`."
                )
            return (
                "This rotation is currently stopped, so assignments take effect when `/rotation start` runs. "
                "Omit `when` (or use `now`) to assign the slot, or start the rotation first."
            )
        case RotationErrorCode.WHEN_OUTSIDE_HORIZON:
            if ctx.horizon_end_utc is not None:
                horizon_ts = format_discord_timestamp(timestamp=ctx.horizon_end_utc, style="f")
                return (
                    f"That time is outside the current schedule horizon (through {horizon_ts}). "
                    "Choose `now` or a time before the horizon ends."
                )
            return "That time is outside the current schedule horizon. Choose `now` or an earlier time."
        case RotationErrorCode.SLOT_SEED_DUPLICATE_USER:
            slot_label = _format_slot_in_team_label(
                slot_name=ctx.slot_name,
                team_name=ctx.team_name,
                fallback="another slot",
            )
            return (
                f"<@{ctx.user_id}> is already assigned to {slot_label}. "
                "Unassign them there first with `/rotation slot unassign` before assigning them here."
            )
        case RotationErrorCode.TARGET_RESTRICTED:
            return (
                f"<@{ctx.user_id}> is currently restricted from rotations "
                "(active timeout or blocked role) and cannot be assigned."
            )
        case RotationErrorCode.TARGET_PREREQUISITES_NOT_MET:
            items = "\n".join(
                f"• {format_rotation_prerequisite_failure(failure=failure, for_self=False)}"
                for failure in ctx.missing_prerequisites
            )
            return f"<@{ctx.user_id}> does not meet all rotation prerequisites yet:\n{items}"
        case RotationErrorCode.ASSIGN_OFF_SCHEDULE_DURATION_REQUIRED:
            return (
                f"<@{ctx.user_id}> has no active availability covering that start time. "
                "Pass an explicit `duration` (from `30m` to `18h` in 30-minute increments) to assign them anyway."
            )
        case RotationErrorCode.SHIFT_OVERLAP_CONFLICT:
            conflict = ctx.overlap_conflict
            if conflict is None:
                return f"<@{ctx.user_id}> already holds an overlapping shift at that time."
            escaped_team = escape_discord_text(text=conflict.conflict_team_name, escape_brackets=True)
            escaped_slot = escape_discord_text(text=conflict.conflict_slot_name, escape_brackets=True)
            start_ts = format_discord_timestamp(timestamp=conflict.conflict_start_utc, style="t")
            end_ts = format_discord_timestamp(timestamp=conflict.conflict_end_utc, style="t")
            base = (
                f"<@{ctx.user_id}> already holds an overlapping shift in `{conflict.conflict_alias}` "
                f"(**{escaped_team} / {escaped_slot}**, {start_ts} - {end_ts})."
            )
            if conflict.is_same_rotation:
                return (
                    f"{base} Use `/rotation slot swap` to swap active holders within this rotation, "
                    "or unassign their other shift first."
                )
            return f"{base} Unassign or adjust that shift in `{conflict.conflict_alias}` first."
        case RotationErrorCode.SLOT_ALREADY_OPEN:
            slot_label = _format_slot_in_team_label(
                slot_name=ctx.slot_name,
                team_name=ctx.team_name,
                fallback="That slot",
            )
            if ctx.target_utc is not None:
                target_ts = format_discord_timestamp(timestamp=ctx.target_utc, style="t")
                return f"Slot {slot_label} is already `OPEN` at {target_ts}."
            return f"Slot {slot_label} is already `OPEN` at that time."
        case RotationErrorCode.SWAP_REQUIRES_RUNNING:
            if ctx.alias is not None:
                return (
                    f"Rotation `{ctx.alias}` is stopped. Start it first with `/rotation start` "
                    "before swapping live slot holders."
                )
            return "You can only swap slots while the rotation is running. Start it first with `/rotation start`."
        case RotationErrorCode.SWAP_SAME_SLOT:
            if ctx.slot_name:
                slot_label = _format_slot_in_team_label(
                    slot_name=ctx.slot_name,
                    team_name=ctx.team_name,
                    fallback="",
                )
                return f"Cannot swap {slot_label} with itself. Choose two different slots."
            return "Choose two different slots to swap."
        case RotationErrorCode.SWAP_NO_ACTIVE_HOLDER:
            if len(ctx.slot_names) == 2:
                if len(ctx.team_names) == 2:
                    label_a = (
                        f"**[{escape_discord_text(text=ctx.team_names[0], escape_brackets=True)}] "
                        f"{escape_discord_text(text=ctx.slot_names[0], escape_brackets=True)}**"
                    )
                    label_b = (
                        f"**[{escape_discord_text(text=ctx.team_names[1], escape_brackets=True)}] "
                        f"{escape_discord_text(text=ctx.slot_names[1], escape_brackets=True)}**"
                    )
                else:
                    label_a = f"**{escape_discord_text(text=ctx.slot_names[0], escape_brackets=True)}**"
                    label_b = f"**{escape_discord_text(text=ctx.slot_names[1], escape_brackets=True)}**"
                return (
                    f"Neither {label_a} nor {label_b} has an active shift holder right now. "
                    "At least one slot must be occupied to swap."
                )
            return "Neither selected slot has an active shift holder right now. At least one slot must be occupied."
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
