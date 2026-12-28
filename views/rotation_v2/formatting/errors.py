"""Exhaustive user-facing error and warning formatters for rotation v2 services."""

from collections.abc import Sequence
from typing import Final, assert_never

from data.rotation_v2.constants import (
    ROTATION_ALIAS_MAX_LENGTH,
    ROTATION_DESCRIPTION_MAX_LENGTH,
    ROTATION_NAME_MAX_LENGTH,
    ROTATION_SLOT_NAME_MAX_LENGTH,
    ROTATION_TEAM_NAME_MAX_LENGTH,
    RotationCheckinStatus,
    RotationFillStatus,
)
from services.party.types import PartyRoleWarningCode
from services.rotation_v2.constants import (
    MAX_ROTATION_TEAMS,
    MAX_SHIFT_BLOCKS,
    MAX_SHIFT_DURATION_HOURS,
    MAX_SLOT_PRIORITIES,
    MAX_TEAM_SLOTS,
    ROTATION_MAX_LEADERS,
    ROTATION_MAX_MEMBERS,
)
from services.rotation_v2.eligibility import RotationEligibilityFailure
from services.rotation_v2.errors import (
    RotationDurationErrorReason,
    RotationV2ErrorCode,
    RotationV2ServiceError,
)
from utils.text import escape_discord_text, format_code_preview, format_discord_timestamp, format_english_list
from views.common import format_validation_error_messages
from views.rotation_v2.formatting.common import ROTATION_NO_LONGER_EXISTS_ERROR, format_rotation_time_range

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

_ACTION_LABELS: Final[dict[str, str]] = {
    "create": "create rotations",
    "edit": "edit",
    "channel": "move",
    "delete": "delete",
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
    "cover": "request cover in",
    "cover_drop": "drop another player's shift in",
    "view": "view",
    "schedule": "view the schedule for",
    "availability": "view availability in",
    "autocomplete": "autocomplete options in",
}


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


def _format_checkin_status_label(*, status: RotationCheckinStatus) -> str:
    """Returns a short user-facing label for a check-in lifecycle state."""
    match status:
        case RotationCheckinStatus.PINGED:
            return "still pending"
        case RotationCheckinStatus.CONFIRMED:
            return "already confirmed"
        case RotationCheckinStatus.DECLINED:
            return "already declined"
        case RotationCheckinStatus.EXPIRED:
            return "already expired"
        case RotationCheckinStatus.CANCELLED:
            return "cancelled"
        case _ as unreachable:
            assert_never(unreachable)


def _format_fill_status_label(*, status: RotationFillStatus) -> str:
    """Returns a short user-facing label for a fill or cover request state."""
    match status:
        case RotationFillStatus.ACTIVE:
            return "still active"
        case RotationFillStatus.FILLED:
            return "already filled"
        case RotationFillStatus.EXPIRED:
            return "already expired"
        case RotationFillStatus.CANCELLED:
            return "cancelled"
        case _ as unreachable:
            assert_never(unreachable)


def _format_invalid_duration_error(
    *,
    reason: RotationDurationErrorReason | None,
    raw_value: str | None,
    max_hours: int | None,
) -> str:
    """Formats a user-facing validation error for shift, cover, or claim duration strings."""
    effective_max = max_hours if max_hours is not None else MAX_SHIFT_DURATION_HOURS
    examples = f"Try something like `30m`, `1h`, `1h 30m`, `until 9:00`, or `all` (up to `{effective_max}h`)."
    if reason is None:
        return f"Invalid duration. {examples}"

    preview = format_code_preview(text=raw_value) if raw_value else None
    match reason:
        case RotationDurationErrorReason.MISSING:
            return f"Please provide a duration. {examples}"
        case RotationDurationErrorReason.MISSING_UNIT:
            if preview:
                return f"`{preview}` is missing a time unit. {examples}"
            return f"Duration is missing a time unit. {examples}"
        case RotationDurationErrorReason.UNPARSEABLE:
            if preview:
                return f"Could not understand duration `{preview}`. {examples}"
            return f"Could not understand that duration. {examples}"
        case RotationDurationErrorReason.NON_POSITIVE:
            return f"Duration must be greater than zero. {examples}"
        case RotationDurationErrorReason.TOO_SHORT:
            return "Duration must cover at least **30m** (1 block)."
        case RotationDurationErrorReason.TOO_LONG:
            return f"Duration cannot exceed **{effective_max}h**."
        case RotationDurationErrorReason.INVALID_UNTIL:
            if preview:
                return f"End time `{preview}` must be after the start time and within `{effective_max}h`."
            return f"End time must be after the start time and within `{effective_max}h`."
        case _ as unreachable:
            assert_never(unreachable)


def format_rotation_role_warnings(*, warnings: Sequence[PartyRoleWarningCode]) -> str | None:
    """Formats deduplicated user-facing warning lines for rotation role sync failures."""
    deduped = tuple(dict.fromkeys(warnings))
    if not deduped:
        return None
    return "\n".join(_ROTATION_ROLE_WARNING_MESSAGES[code] for code in deduped)


def format_rotation_missing_permissions(*, permissions: Sequence[str]) -> str:
    """Formats Discord permission names into a readable English list."""
    labels = [_PERMISSION_LABELS.get(perm, perm.replace("_", " ").title()) for perm in dict.fromkeys(permissions)]
    return format_english_list(items=labels)


def format_rotation_eligibility_failure(
    *,
    failure: RotationEligibilityFailure,
    for_self: bool = True,
) -> str:
    """Formats one eligibility failure either as a self-actionable tip or a third-party reason."""
    match failure:
        case RotationEligibilityFailure.MISSING_TIMEZONE:
            return (
                "Set your personal timezone with `/settings timezone`."
                if for_self
                else "missing timezone (`/settings timezone`)"
            )
        case RotationEligibilityFailure.MISSING_CHARACTER:
            return (
                "Register at least 1 character with `/characters add`."
                if for_self
                else "no registered character (`/characters add`)"
            )
        case RotationEligibilityFailure.AVAILABILITY_PAUSED:
            return "Unpause your availability in `/availability`." if for_self else "availability paused"
        case RotationEligibilityFailure.MISSING_AVAILABILITY:
            return (
                "Configure active hours in `/availability`." if for_self else "no active availability (`/availability`)"
            )
        case RotationEligibilityFailure.NOT_IN_SERVER:
            return "You must be a member of this Discord server." if for_self else "not in this server"
        case RotationEligibilityFailure.TIMED_OUT:
            return "You are currently timed out from rotations." if for_self else "currently timed out"
        case RotationEligibilityFailure.BLOCKED_ROLE:
            return "You have a server-configured blocked role." if for_self else "holds a blocked role"
        case _ as unreachable:
            assert_never(unreachable)


def format_rotation_v2_error_message(*, error: RotationV2ServiceError) -> str:
    """Formats a user-facing message for every `RotationV2ErrorCode` raised by v2 services."""
    ctx = error.context
    match error.code:
        case RotationV2ErrorCode.ALIAS_RESERVED:
            safe_alias = format_code_preview(text=ctx.alias or "")
            return f"`{safe_alias}` is a reserved keyword and cannot be used as a rotation alias."
        case RotationV2ErrorCode.SHIFT_DURATION_EXCEEDED:
            max_hours = ctx.max_hours if ctx.max_hours is not None else MAX_SHIFT_DURATION_HOURS
            return f"A continuous shift cannot exceed **{max_hours} hours**."
        case RotationV2ErrorCode.SEED_BLOCK_COUNT_INVALID:
            max_blocks = ctx.max_blocks if ctx.max_blocks is not None else MAX_SHIFT_BLOCKS
            return f"Pre-start assignment duration must be between **1** and **{max_blocks}** 30-minute blocks."
        case RotationV2ErrorCode.MEMBER_CAPACITY_REACHED:
            max_members = ctx.max_limit if ctx.max_limit is not None else ROTATION_MAX_MEMBERS
            if ctx.alias is not None:
                return f"Rotation `{ctx.alias}` cannot exceed {max_members} roster members."
            return f"This rotation cannot exceed {max_members} roster members."
        case RotationV2ErrorCode.LEADER_CAPACITY_REACHED:
            max_leaders = ctx.max_limit if ctx.max_limit is not None else ROTATION_MAX_LEADERS
            return f"This rotation cannot exceed {max_leaders} leaders."
        case RotationV2ErrorCode.TEAM_CAPACITY_REACHED:
            max_teams = ctx.max_limit if ctx.max_limit is not None else MAX_ROTATION_TEAMS
            return f"This rotation cannot exceed {max_teams} teams."
        case RotationV2ErrorCode.SLOT_CAPACITY_REACHED:
            max_slots = ctx.max_limit if ctx.max_limit is not None else MAX_TEAM_SLOTS
            if ctx.team_name:
                escaped_team = escape_discord_text(text=ctx.team_name, escape_brackets=True)
                return f"Team **{escaped_team}** cannot exceed {max_slots} slots."
            return f"Each team cannot exceed {max_slots} slots."
        case RotationV2ErrorCode.PRIORITY_CAPACITY_REACHED:
            max_priorities = ctx.max_limit if ctx.max_limit is not None else MAX_SLOT_PRIORITIES
            return f"A slot cannot exceed {max_priorities} priority members."
        case RotationV2ErrorCode.PRIORITY_NOT_ROSTER_MEMBER:
            mentions = format_english_list(items=[f"<@{uid}>" for uid in ctx.non_member_user_ids])
            verb = "is" if len(ctx.non_member_user_ids) == 1 else "are"
            return f"{mentions} {verb} not on this rotation's roster. Add them with `/rotation member add` first."
        case RotationV2ErrorCode.ALREADY_RUNNING:
            if ctx.alias is not None:
                return f"Rotation `{ctx.alias}` is already running."
            return "This rotation is already running."
        case RotationV2ErrorCode.ALREADY_STOPPED:
            if ctx.alias is not None:
                return f"Rotation `{ctx.alias}` is already stopped."
            return "This rotation is already stopped."
        case RotationV2ErrorCode.NO_SLOTS_CONFIGURED:
            if ctx.alias is not None:
                return (
                    f"Rotation `{ctx.alias}` has no slots configured yet. "
                    "Add at least 1 slot first with `/rotation slot add`."
                )
            return "This rotation has no slots configured yet. Add at least 1 slot first with `/rotation slot add`."
        case RotationV2ErrorCode.LAST_SLOTTED_TEAM_RUNNING:
            return (
                "Cannot remove the last team with slots while the rotation is running. "
                "Add slots to another team first or run `/rotation stop`."
            )
        case RotationV2ErrorCode.LAST_SLOT_RUNNING:
            return (
                "Cannot remove the last slot while the rotation is running. "
                "Add another slot first or run `/rotation stop`."
            )
        case RotationV2ErrorCode.INVALID_BLOCK_TRANSITION:
            if ctx.detail:
                return f"That block change is not allowed right now: {escape_discord_text(text=ctx.detail)}."
            return "That block change is not allowed right now."
        case RotationV2ErrorCode.ROTATION_NOT_FOUND:
            if ctx.alias is not None:
                safe_alias = format_code_preview(text=ctx.alias)
                return f"Could not find a rotation with alias `{safe_alias}`."
            return ROTATION_NO_LONGER_EXISTS_ERROR
        case RotationV2ErrorCode.CHANNEL_NOT_BOUND:
            return (
                "This channel is not bound to a rotation. Run `/rotation list` to see all rotations and their channels."
            )
        case RotationV2ErrorCode.PERMISSION_DENIED:
            action_phrase = _ACTION_LABELS.get(ctx.action or "", ctx.action or "manage")
            if ctx.requires_admin:
                if ctx.alias is not None:
                    return f"Only a server admin can {action_phrase} `{ctx.alias}`."
                return f"Only a server admin can {action_phrase} this rotation."
            if ctx.is_leaderless and ctx.alias is not None:
                return (
                    f"Rotation `{ctx.alias}` currently has no leaders, so only a server admin can {action_phrase} it."
                )
            if ctx.alias is not None:
                return f"Only a rotation leader or a server admin can {action_phrase} `{ctx.alias}`."
            return f"Only a rotation leader or a server admin can {action_phrase} this rotation."
        case RotationV2ErrorCode.ALIAS_ALREADY_EXISTS:
            safe_alias = format_code_preview(text=ctx.alias or "")
            return f"A rotation with alias `{safe_alias}` already exists in this server."
        case RotationV2ErrorCode.CHANNEL_ALREADY_BOUND:
            channel_label = f"<#{ctx.channel_id}>" if ctx.channel_id else "That channel"
            if ctx.conflict_alias:
                return (
                    f"{channel_label} is already bound to rotation `{ctx.conflict_alias}`. "
                    "Use `/rotation channel` to move it or choose a different channel."
                )
            return f"{channel_label} is already bound to another rotation in this server."
        case RotationV2ErrorCode.ROLE_ALREADY_ASSIGNED:
            role_label = f"<@&{ctx.role_id}>" if ctx.role_id else "That role"
            return f"{role_label} is already assigned to another rotation in this server."
        case RotationV2ErrorCode.INVALID_NAME:
            max_len = ctx.max_limit if ctx.max_limit is not None else ROTATION_NAME_MAX_LENGTH
            return f"Rotation name must be 1-{max_len} characters."
        case RotationV2ErrorCode.INVALID_ALIAS:
            max_len = ctx.max_limit if ctx.max_limit is not None else ROTATION_ALIAS_MAX_LENGTH
            if ctx.alias:
                safe_alias = format_code_preview(text=ctx.alias)
                return (
                    f"Invalid rotation alias `{safe_alias}`. Aliases must be 1-{max_len} lowercase characters "
                    "using only letters, numbers, `-`, or `_`."
                )
            return f"Please provide a rotation alias (1-{max_len} lowercase characters: letters, numbers, `-`, or `_`)."
        case RotationV2ErrorCode.INVALID_DESCRIPTION:
            max_len = ctx.max_limit if ctx.max_limit is not None else ROTATION_DESCRIPTION_MAX_LENGTH
            return f"Rotation description must be {max_len} characters or fewer."
        case RotationV2ErrorCode.INVALID_TEAM_NAME:
            max_len = ctx.max_limit if ctx.max_limit is not None else ROTATION_TEAM_NAME_MAX_LENGTH
            return f"Team name must be 1-{max_len} characters."
        case RotationV2ErrorCode.INVALID_SLOT_NAME:
            max_len = ctx.max_limit if ctx.max_limit is not None else ROTATION_SLOT_NAME_MAX_LENGTH
            return f"Slot name must be 1-{max_len} characters."
        case RotationV2ErrorCode.TEAM_NOT_FOUND:
            if ctx.team_name:
                escaped_team = escape_discord_text(text=ctx.team_name, escape_brackets=True)
                return f"Could not find team **{escaped_team}** in this rotation."
            return "Could not find that team in this rotation."
        case RotationV2ErrorCode.TEAM_ALREADY_EXISTS:
            escaped_team = escape_discord_text(text=ctx.team_name or "", escape_brackets=True)
            return f"A team named **{escaped_team}** already exists in this rotation."
        case RotationV2ErrorCode.NO_TEAMS_CONFIGURED:
            return "This rotation has no teams configured yet. Add one first with `/rotation team add`."
        case RotationV2ErrorCode.TEAM_REQUIRED_MULTI_TEAM:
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
        case RotationV2ErrorCode.SLOT_NOT_FOUND:
            if ctx.slot_name and ctx.team_name:
                escaped_slot = escape_discord_text(text=ctx.slot_name, escape_brackets=True)
                escaped_team = escape_discord_text(text=ctx.team_name, escape_brackets=True)
                return f"Could not find slot **{escaped_slot}** in team **{escaped_team}**."
            if ctx.slot_name:
                escaped_slot = escape_discord_text(text=ctx.slot_name, escape_brackets=True)
                return f"Could not find slot **{escaped_slot}** in this rotation."
            return "Could not find that slot in this rotation."
        case RotationV2ErrorCode.SLOT_ALREADY_EXISTS:
            escaped_slot = escape_discord_text(text=ctx.slot_name or "", escape_brackets=True)
            if ctx.team_name:
                escaped_team = escape_discord_text(text=ctx.team_name, escape_brackets=True)
                return f"A slot named **{escaped_slot}** already exists in team **{escaped_team}**."
            return f"A slot named **{escaped_slot}** already exists in that team."
        case RotationV2ErrorCode.SLOT_AMBIGUOUS:
            escaped_slot = escape_discord_text(text=ctx.slot_name or "that slot", escape_brackets=True)
            teams_list = format_english_list(
                items=[
                    f"**{escape_discord_text(text=name, escape_brackets=True)}**" for name in ctx.matching_team_names
                ]
            )
            return (
                f"Slot **{escaped_slot}** exists on multiple teams ({teams_list}). "
                "Specify `team:` or choose a suggestion from autocomplete."
            )
        case RotationV2ErrorCode.USER_NOT_IN_ROSTER:
            target = f"<@{ctx.user_id}> is" if ctx.user_id is not None else "You are"
            alias_suffix = f" of `{ctx.alias}`" if ctx.alias is not None else " of this rotation"
            return f"{target} not on the roster{alias_suffix}."
        case RotationV2ErrorCode.MEMBER_INELIGIBLE:
            if ctx.eligibility_failures:
                items = "\n".join(
                    f"• {format_rotation_eligibility_failure(failure=failure, for_self=(ctx.user_id is None))}"
                    for failure in dict.fromkeys(ctx.eligibility_failures)
                )
                if ctx.user_id is not None:
                    return f"<@{ctx.user_id}> does not meet all rotation requirements yet:\n{items}"
                return f"You do not meet all rotation requirements yet:\n{items}"
            if ctx.user_id is not None:
                return f"<@{ctx.user_id}> does not meet all rotation requirements."
            return "You do not meet all rotation requirements."
        case RotationV2ErrorCode.SEED_CONFLICT:
            slot_label = _format_slot_in_team_label(
                slot_name=ctx.slot_name,
                team_name=ctx.team_name,
                fallback="another slot",
            )
            return (
                f"<@{ctx.user_id}> is already pre-assigned to {slot_label}. "
                "Unassign them there first with `/rotation slot unassign`."
            )
        case RotationV2ErrorCode.SEED_REQUIRES_STOPPED:
            return "Pre-start assignments can only be edited while the rotation is stopped."
        case RotationV2ErrorCode.ALREADY_IN_ROSTER:
            target = f"<@{ctx.user_id}> is" if ctx.user_id is not None else "You are"
            alias_suffix = f" of `{ctx.alias}`" if ctx.alias is not None else " of this rotation"
            return f"{target} already on the roster{alias_suffix}."
        case RotationV2ErrorCode.PRIVATE_ROTATION_JOIN:
            alias_text = f"`{ctx.alias}`" if ctx.alias is not None else "This rotation"
            return f"Rotation {alias_text} is private. Ask a rotation leader or a server admin to add you."
        case RotationV2ErrorCode.ROTATION_NOT_RUNNING:
            if ctx.alias is not None:
                return f"Rotation `{ctx.alias}` is stopped. Start it first with `/rotation start`."
            return "This rotation is stopped. Start it first with `/rotation start`."
        case RotationV2ErrorCode.INVALID_DURATION:
            return _format_invalid_duration_error(
                reason=ctx.duration_reason,
                raw_value=ctx.raw_value,
                max_hours=ctx.max_hours,
            )
        case RotationV2ErrorCode.CHECKIN_NOT_FOUND:
            return "This check-in prompt could not be found."
        case RotationV2ErrorCode.CHECKIN_ALREADY_RESOLVED:
            if ctx.checkin_status is not None:
                status_label = _format_checkin_status_label(status=ctx.checkin_status)
                return f"This check-in is {status_label}."
            return "This check-in has already been resolved."
        case RotationV2ErrorCode.CHECKIN_NOT_ASSIGNED_USER:
            return "Only the assigned player can respond to this check-in prompt."
        case RotationV2ErrorCode.NO_SCHEDULED_BLOCKS:
            return (
                "You do not have any active or upcoming shifts in the next 24 hours. "
                "If your availability changed, edit `/availability` instead."
            )
        case RotationV2ErrorCode.NOT_IN_ACTIVE_SHIFT:
            return (
                "You are not currently holding an active shift. "
                "Specify `when` and `duration` to release an upcoming portion of your shift, "
                "or click **Can't Make It** on your check-in prompt."
            )
        case RotationV2ErrorCode.COVER_BLOCKS_NOT_ASSIGNED:
            if ctx.start_utc is not None and ctx.end_utc is not None:
                window = format_rotation_time_range(start_utc=ctx.start_utc, end_utc=ctx.end_utc)
                return f"You are not assigned to all blocks in {window}."
            return "You are not assigned to the requested block(s)."
        case RotationV2ErrorCode.COVER_ALREADY_ACTIVE:
            slot_label = _format_slot_in_team_label(
                slot_name=ctx.slot_name,
                team_name=ctx.team_name,
                fallback="this slot",
            )
            return f"A cover search is already active on {slot_label}."
        case RotationV2ErrorCode.FILL_REQUEST_NOT_FOUND:
            return "This cover or fill request could not be found."
        case RotationV2ErrorCode.FILL_REQUEST_ALREADY_CLOSED:
            if ctx.fill_status is not None:
                status_label = _format_fill_status_label(status=ctx.fill_status)
                return f"This cover request is {status_label}."
            return "This cover request has already been closed."
        case RotationV2ErrorCode.FILL_REQUEST_NOT_HOLDER_BACKED:
            return "This opening is already `OPEN` and has no holder to keep or drop."
        case RotationV2ErrorCode.FILL_NOT_HOLDER:
            return "Only the current slot holder can keep this cover request."
        case RotationV2ErrorCode.CLAIM_GAP_UNAVAILABLE:
            slot_label = _format_slot_in_team_label(
                slot_name=ctx.slot_name,
                team_name=ctx.team_name,
                fallback="that slot",
            )
            return f"That opening on {slot_label} is no longer available to claim."
        case RotationV2ErrorCode.CLAIM_WINDOW_NOT_IMMINENT:
            return (
                "Claims are only available for active or imminent openings (within 15 minutes). "
                "Update `/availability` to be scheduled for later open hours."
            )
        case RotationV2ErrorCode.CLAIM_ALREADY_HOLDER:
            return "You already hold this opening."
        case RotationV2ErrorCode.CLAIM_EXCEEDS_GAP:
            if ctx.max_blocks is not None and ctx.max_blocks > 0:
                max_minutes = ctx.max_blocks * 30
                hours, minutes = divmod(max_minutes, 60)
                limit_label = f"{hours}h {minutes}m" if hours and minutes else (f"{hours}h" if hours else f"{minutes}m")
                return f"You can claim at most **{limit_label}** of this opening before the next shift or 18h limit."
            return "That duration exceeds the available claim window."
        case RotationV2ErrorCode.CLAIM_USER_CONFLICT:
            parts = ["You are already booked in another rotation during that window"]
            if ctx.conflict_alias:
                parts.append(f"(`{ctx.conflict_alias}`)")
            if ctx.start_utc is not None:
                parts.append(f"at {format_discord_timestamp(timestamp=ctx.start_utc, style='t')}")
            return " ".join(parts) + "."
        case RotationV2ErrorCode.WHEN_OUTSIDE_HORIZON:
            if ctx.end_utc is not None:
                horizon_ts = format_discord_timestamp(timestamp=ctx.end_utc, style="f")
                return (
                    f"That time is outside the current schedule horizon (through {horizon_ts}). "
                    "Choose `now` or an earlier time."
                )
            return "That time is outside the current schedule horizon. Choose `now` or an earlier time."
        case RotationV2ErrorCode.ASSIGN_USER_CONFLICT:
            target = f"<@{ctx.user_id}>" if ctx.user_id is not None else "That player"
            details: list[str] = []
            if ctx.conflict_alias:
                details.append(f"`{ctx.conflict_alias}`")
            if ctx.conflict_slot_name:
                details.append(
                    _format_slot_in_team_label(
                        slot_name=ctx.conflict_slot_name,
                        team_name=ctx.conflict_team_name,
                        fallback=ctx.conflict_slot_name,
                    )
                )
            detail_text = f" ({', '.join(details)})" if details else ""
            time_text = (
                f" at {format_discord_timestamp(timestamp=ctx.start_utc, style='t')}"
                if ctx.start_utc is not None
                else ""
            )
            return f"{target} already holds an overlapping shift{detail_text}{time_text}."
        case RotationV2ErrorCode.SLOT_ALREADY_OPEN:
            slot_label = _format_slot_in_team_label(
                slot_name=ctx.slot_name,
                team_name=ctx.team_name,
                fallback="That slot",
            )
            if ctx.start_utc is not None:
                target_ts = format_discord_timestamp(timestamp=ctx.start_utc, style="t")
                return f"Slot {slot_label} is already `OPEN` at {target_ts}."
            return f"Slot {slot_label} is already `OPEN` at that time."
        case RotationV2ErrorCode.SWAP_SAME_SLOT:
            if ctx.slot_name:
                slot_label = _format_slot_in_team_label(
                    slot_name=ctx.slot_name,
                    team_name=ctx.team_name,
                    fallback="",
                )
                return f"Cannot swap {slot_label} with itself. Choose two different slots."
            return "Choose two different slots to swap."
        case RotationV2ErrorCode.SWAP_NO_ACTIVE_HOLDER:
            if ctx.slot_name and ctx.second_slot_name:
                label_a = _format_slot_in_team_label(
                    slot_name=ctx.slot_name,
                    team_name=ctx.team_name,
                    fallback=ctx.slot_name,
                )
                label_b = _format_slot_in_team_label(
                    slot_name=ctx.second_slot_name,
                    team_name=ctx.second_team_name,
                    fallback=ctx.second_slot_name,
                )
                return (
                    f"Neither {label_a} nor {label_b} has an active shift holder right now. "
                    "At least one slot must be occupied to swap."
                )
            return "Neither selected slot has an active shift holder right now. At least one slot must be occupied."
        case _ as unreachable:
            assert_never(unreachable)


def format_rotation_v2_validation_errors(*, errors: Sequence[RotationV2ServiceError]) -> str:
    """Formats one or more validation `RotationV2ServiceError`s into a single user-facing notice."""
    return format_validation_error_messages(
        errors=errors,
        format_error=lambda err: format_rotation_v2_error_message(error=err),
        error_label="RotationV2ServiceError",
    )
