from collections.abc import Sequence
from typing import assert_never

import discord

from data.rotation.constants import (
    MAX_SLOT_PRIORITIES,
    ROTATION_SLOT_NAME_MAX_LENGTH,
    ROTATION_TEAM_NAME_MAX_LENGTH,
)
from data.rotation.models import Rotation
from services.party.types import PartyRoleWarningCode
from services.rotation.types import (
    AddRotationMembersOutcome,
    CreateRotationSlotOutcome,
    CreateRotationTeamOutcome,
    DeleteRotationSlotOutcome,
    DeleteRotationTeamOutcome,
    DemoteRotationLeadersOutcome,
    EditRotationResult,
    JoinRotationResult,
    LeaveRotationResult,
    PromoteRotationLeadersOutcome,
    RemoveRotationMemberOutcome,
    RenameRotationSlotOutcome,
    RenameRotationTeamOutcome,
    RotationPrerequisiteFailure,
    SkippedSeedWarning,
    UpdateRotationChannelResult,
    UpdateSlotPrioritiesOutcome,
)
from utils.text import escape_discord_text, format_bounded_discord_text, format_english_list
from views.rotation.formatting.common import (
    MAX_SKIPPED_SEED_WARNINGS_CHARS,
    ROTATION_BECAME_LEADERLESS_NOTICE,
    ROTATION_EMBED_COLOR,
    format_rotation_access_label,
    pluralize,
)
from views.rotation.formatting.errors import (
    format_rotation_prerequisite_failure,
    format_rotation_role_warnings,
)


def _append_role_warnings(*, text: str, warnings: Sequence[PartyRoleWarningCode]) -> str:
    formatted_warnings = format_rotation_role_warnings(warnings=warnings)
    if formatted_warnings is None:
        return text
    return f"{text}\n{formatted_warnings}"


def _format_skipped_seed_prereq_label(*, failure: RotationPrerequisiteFailure) -> str:
    """Returns a short plain-language label for one missing prerequisite on a skipped seed."""
    match failure:
        case RotationPrerequisiteFailure.MISSING_TIMEZONE:
            return "missing timezone"
        case RotationPrerequisiteFailure.MISSING_CHARACTER:
            return "no registered character"
        case RotationPrerequisiteFailure.AVAILABILITY_PAUSED:
            return "availability paused"
        case RotationPrerequisiteFailure.MISSING_AVAILABILITY:
            return "no active availability"
        case _:
            assert_never(failure)


def _format_skipped_seed_reason(
    *,
    warning: SkippedSeedWarning,
    include_prerequisite_details: bool = True,
) -> str:
    """Formats the parenthetical skip reason for a pre-start slot seed warning."""
    match warning.reason:
        case "not_member":
            return "not on the roster"
        case "departed":
            return "left server"
        case "restricted":
            return "restricted"
        case "prerequisites_not_met":
            if include_prerequisite_details and warning.missing_prerequisites:
                labels = [
                    _format_skipped_seed_prereq_label(failure=failure)
                    for failure in dict.fromkeys(warning.missing_prerequisites)
                ]
                return f"missing prerequisites: {format_english_list(items=labels)}"
            return "missing prerequisites"
        case "already_booked":
            return "already booked on another shift"
        case _:
            assert_never(warning.reason)


def _format_skipped_seed_tail(*, remaining: int) -> str:
    """Formats the summary tail line when skipped-seed warnings are truncated."""
    noun = pluralize(count=remaining, singular="seed")
    return f"-# (+{remaining} more skipped {noun})"


def _format_skipped_seed_line(
    *,
    warning: SkippedSeedWarning,
    max_team_name_length: int,
    max_slot_name_length: int,
    include_prerequisite_details: bool,
) -> str:
    """Formats one bounded bullet line for a skipped pre-start slot seed."""
    escaped_team = format_bounded_discord_text(
        text=warning.team_name,
        max_length=max_team_name_length,
        escape_brackets=True,
    )
    escaped_slot = format_bounded_discord_text(
        text=warning.slot_name,
        max_length=max_slot_name_length,
        escape_brackets=True,
    )
    reason = _format_skipped_seed_reason(
        warning=warning,
        include_prerequisite_details=include_prerequisite_details,
    )
    return f"• **[{escaped_team}] {escaped_slot}** - <@{warning.user_id}> skipped ({reason})"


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
        shift_noun = pluralize(count=shift_count, singular="shift")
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
        shift_noun = pluralize(count=shift_count, singular="shift")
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


def format_rotation_team_added_message(*, outcome: CreateRotationTeamOutcome) -> str:
    """Formats ephemeral confirmation text after adding a team to a rotation."""
    escaped_team = escape_discord_text(text=outcome.team.name, escape_brackets=True)
    escaped_rot = escape_discord_text(text=outcome.rotation.party.name, escape_brackets=True)
    return f"Added team **{escaped_team}** to **{escaped_rot}** (`{outcome.rotation.party.alias}`)."


def format_rotation_team_renamed_message(*, outcome: RenameRotationTeamOutcome) -> str:
    """Formats ephemeral confirmation text after renaming a rotation team."""
    escaped_team = escape_discord_text(text=outcome.team.name, escape_brackets=True)
    escaped_rot = escape_discord_text(text=outcome.rotation.party.name, escape_brackets=True)
    if not outcome.changed:
        return f"Team **{escaped_team}** in **{escaped_rot}** (`{outcome.rotation.party.alias}`) already has that name."
    escaped_prev = escape_discord_text(text=outcome.previous_name, escape_brackets=True)
    return (
        f"Renamed team **{escaped_prev}** to **{escaped_team}** in "
        f"**{escaped_rot}** (`{outcome.rotation.party.alias}`)."
    )


def format_rotation_team_deleted_message(*, outcome: DeleteRotationTeamOutcome) -> str:
    """Formats ephemeral confirmation text after deleting a rotation team."""
    escaped_team = escape_discord_text(text=outcome.deleted_team.name, escape_brackets=True)
    escaped_rot = escape_discord_text(text=outcome.rotation.party.name, escape_brackets=True)
    if outcome.deleted_slot_count > 0:
        slot_noun = pluralize(count=outcome.deleted_slot_count, singular="slot")
        return (
            f"Removed team **{escaped_team}** ({outcome.deleted_slot_count} {slot_noun}) "
            f"from **{escaped_rot}** (`{outcome.rotation.party.alias}`)."
        )
    return f"Removed team **{escaped_team}** from **{escaped_rot}** (`{outcome.rotation.party.alias}`)."


def format_rotation_slot_added_message(*, outcome: CreateRotationSlotOutcome) -> str:
    """Formats ephemeral confirmation text after adding a slot to a rotation team."""
    escaped_slot = escape_discord_text(text=outcome.slot.name, escape_brackets=True)
    escaped_team = escape_discord_text(text=outcome.team.name, escape_brackets=True)
    escaped_rot = escape_discord_text(text=outcome.rotation.party.name, escape_brackets=True)
    return (
        f"Added slot **{escaped_slot}** to team **{escaped_team}** in "
        f"**{escaped_rot}** (`{outcome.rotation.party.alias}`)."
    )


def format_rotation_slot_renamed_message(*, outcome: RenameRotationSlotOutcome) -> str:
    """Formats ephemeral confirmation text after renaming a rotation slot."""
    escaped_slot = escape_discord_text(text=outcome.slot.name, escape_brackets=True)
    escaped_team = escape_discord_text(text=outcome.team.name, escape_brackets=True)
    if not outcome.changed:
        return f"Slot **{escaped_slot}** in team **{escaped_team}** already has that name."
    escaped_prev = escape_discord_text(text=outcome.previous_name, escape_brackets=True)
    return f"Renamed slot **{escaped_prev}** to **{escaped_slot}** in team **{escaped_team}**."


def format_rotation_slot_deleted_message(*, outcome: DeleteRotationSlotOutcome) -> str:
    """Formats ephemeral confirmation text after deleting a rotation slot."""
    escaped_slot = escape_discord_text(text=outcome.deleted_slot.name, escape_brackets=True)
    escaped_team = escape_discord_text(text=outcome.team.name, escape_brackets=True)
    escaped_rot = escape_discord_text(text=outcome.rotation.party.name, escape_brackets=True)
    return (
        f"Removed slot **{escaped_slot}** from team **{escaped_team}** in "
        f"**{escaped_rot}** (`{outcome.rotation.party.alias}`)."
    )


def format_rotation_slot_priorities_updated_message(*, outcome: UpdateSlotPrioritiesOutcome) -> str:
    """Formats ephemeral confirmation text after updating a slot's priority member pool."""
    escaped_slot = escape_discord_text(text=outcome.slot.name, escape_brackets=True)
    escaped_team = escape_discord_text(text=outcome.team.name, escape_brackets=True)
    if not outcome.priority_user_ids:
        return f"Cleared priority members for slot **{escaped_slot}** in team **{escaped_team}**."
    mentions = format_english_list(items=[f"<@{uid}>" for uid in outcome.priority_user_ids])
    return (
        f"Updated priority members for slot **{escaped_slot}** in team **{escaped_team}** "
        f"({len(outcome.priority_user_ids)}/{MAX_SLOT_PRIORITIES}): {mentions}."
    )


def format_rotation_skipped_seed_warnings(
    *,
    warnings: Sequence[SkippedSeedWarning],
    max_chars: int | None = MAX_SKIPPED_SEED_WARNINGS_CHARS,
    max_team_name_length: int = ROTATION_TEAM_NAME_MAX_LENGTH,
    max_slot_name_length: int = ROTATION_SLOT_NAME_MAX_LENGTH,
    include_prerequisite_details: bool = True,
) -> str | None:
    """Formats non-blocking skipped-seed warnings bounded to `max_chars` with a summary tail."""
    if not warnings:
        return None
    if max_chars is not None and max_chars <= 0:
        return None

    heading = "### Skipped Seeds"
    lines = [
        _format_skipped_seed_line(
            warning=warning,
            max_team_name_length=max_team_name_length,
            max_slot_name_length=max_slot_name_length,
            include_prerequisite_details=include_prerequisite_details,
        )
        for warning in warnings
    ]

    if max_chars is None:
        return f"{heading}\n" + "\n".join(lines)

    # Pack as many warning lines as fit while reserving space for a tail summary if any are omitted.
    total = len(lines)
    included: list[str] = []
    used_chars = len(heading)
    for idx, line in enumerate(lines):
        remaining_after = total - (idx + 1)
        tail = f"\n{_format_skipped_seed_tail(remaining=remaining_after)}" if remaining_after > 0 else ""
        if used_chars + 1 + len(line) + len(tail) <= max_chars:
            included.append(line)
            used_chars += 1 + len(line)
        else:
            break

    if included:
        remaining = total - len(included)
        if remaining > 0:
            return f"{heading}\n" + "\n".join(included) + f"\n{_format_skipped_seed_tail(remaining=remaining)}"
        return f"{heading}\n" + "\n".join(included)

    # Fallback when even a single warning line cannot fit inside max_chars.
    noun = pluralize(count=total, singular="seed")
    compact_notice = f"{heading}\n-# {total} skipped {noun} omitted due to length."
    if len(compact_notice) <= max_chars:
        return compact_notice
    short_tail = f"-# (+{total} skipped {noun})"
    if len(short_tail) <= max_chars:
        return short_tail
    return None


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
