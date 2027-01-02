"""Confirmation and warning notice formatters for rotation v2 CRUD, roster, and seed operations."""

from collections.abc import Sequence
from typing import assert_never

import discord

from data.rotation_v2.constants import ROTATION_SLOT_NAME_MAX_LENGTH, ROTATION_TEAM_NAME_MAX_LENGTH
from services.party.types import PartyRoleWarningCode
from services.rotation_v2.constants import MAX_SLOT_PRIORITIES
from services.rotation_v2.leaders import DemoteLeadersResult, PromoteLeadersResult
from services.rotation_v2.lifecycle import SkippedSeedReason, SkippedSeedWarning
from services.rotation_v2.members import AddMembersResult, JoinRotationResult, RemoveMemberResult
from services.rotation_v2.rotations import (
    CreateRotationResult,
    DeleteRotationResult,
    EditRotationResult,
    MoveRotationChannelResult,
)
from services.rotation_v2.slots import (
    CreateSlotResult,
    DeleteSlotResult,
    RenameSlotResult,
    UpdateSlotPrioritiesResult,
)
from services.rotation_v2.teams import CreateTeamResult, DeleteTeamResult, RenameTeamResult
from utils.discord_text import escape_discord_text
from utils.text import format_english_list
from views.rotation_v2.formatting.common import (
    MAX_SKIPPED_SEED_WARNINGS_CHARS,
    ROTATION_BECAME_LEADERLESS_NOTICE,
    ROTATION_EMBED_COLOR,
    format_bounded_bullet_section,
    format_rotation_access_label,
    format_rotation_slot_label,
    pluralize,
)
from views.rotation_v2.formatting.errors import (
    format_rotation_eligibility_failure,
    format_rotation_role_warnings,
)


def _append_role_warnings(*, text: str, warnings: Sequence[PartyRoleWarningCode]) -> str:
    formatted_warnings = format_rotation_role_warnings(warnings=warnings)
    if formatted_warnings is None:
        return text
    return f"{text}\n{formatted_warnings}"


def _format_skipped_seed_reason(
    *,
    warning: SkippedSeedWarning,
    include_eligibility_details: bool = True,
) -> str:
    """Formats the parenthetical skip reason for a pre-start slot seed warning."""
    match warning.reason:
        case SkippedSeedReason.NOT_ROSTER_MEMBER:
            return "not on the roster"
        case SkippedSeedReason.INELIGIBLE:
            if include_eligibility_details and warning.eligibility_failures:
                labels = [
                    format_rotation_eligibility_failure(failure=failure, for_self=False)
                    for failure in dict.fromkeys(warning.eligibility_failures)
                ]
                return f"ineligible: {format_english_list(items=labels)}"
            return "ineligible"
        case SkippedSeedReason.CONFLICT_OTHER_ROTATION:
            return "already booked in another rotation"
        case SkippedSeedReason.DUPLICATE_USER:
            return "already assigned on another slot"
        case SkippedSeedReason.INVALID_DURATION:
            return "invalid pre-start duration"
        case _ as unreachable:
            assert_never(unreachable)


def _format_skipped_seed_line(
    *,
    warning: SkippedSeedWarning,
    max_team_name_length: int,
    max_slot_name_length: int,
    include_eligibility_details: bool,
    has_multiple_teams: bool,
) -> str:
    """Formats one bounded bullet line for a skipped pre-start slot seed."""
    slot_label = format_rotation_slot_label(
        slot_name=warning.slot.name,
        team_name=warning.team_name if has_multiple_teams else None,
        max_team_len=max_team_name_length,
        max_slot_len=max_slot_name_length,
    )
    reason = _format_skipped_seed_reason(
        warning=warning,
        include_eligibility_details=include_eligibility_details,
    )
    return f"• {slot_label} - <@{warning.user_id}> skipped ({reason})"


def format_rotation_created_message(
    *,
    result: CreateRotationResult,
    role_warnings: Sequence[PartyRoleWarningCode] = (),
) -> str:
    """Formats confirmation text after creating a rotation."""
    escaped_name = escape_discord_text(text=result.rotation.name, escape_brackets=True)
    return _append_role_warnings(
        text=f"Created rotation **{escaped_name}** (`{result.rotation.alias}`).",
        warnings=role_warnings,
    )


def format_rotation_display_update_failed_message(*, confirmation: str, changed: bool = True) -> str:
    """Appends a notice that the submission succeeded even though the display could not be updated."""
    suffix = (
        "Your change went through, but I couldn't update the display." if changed else "I couldn't update the display."
    )
    return f"{confirmation}\n{suffix}"


def format_rotation_edited_message(
    *,
    result: EditRotationResult,
    role_warnings: Sequence[PartyRoleWarningCode] = (),
) -> str:
    """Formats confirmation text after editing a rotation's metadata."""
    rotation = result.rotation
    previous = result.previous
    escaped_name = escape_discord_text(text=rotation.name, escape_brackets=True)
    alias_note = f" (renamed from `{previous.alias}`)" if result.alias_changed else ""
    access_label = format_rotation_access_label(access=rotation.access)
    desc_line = (
        f"\n**Description:** {escape_discord_text(text=rotation.description, escape_brackets=True)}"
        if rotation.description
        else ""
    )
    return _append_role_warnings(
        text=f"Updated rotation **{escaped_name}** (`{rotation.alias}`){alias_note}: {access_label}.{desc_line}",
        warnings=role_warnings,
    )


def format_rotation_channel_updated_message(*, result: MoveRotationChannelResult) -> str:
    """Formats confirmation text after moving a rotation's bound channel."""
    escaped_name = escape_discord_text(text=result.rotation.name, escape_brackets=True)
    if not result.changed:
        return (
            f"Rotation **{escaped_name}** (`{result.rotation.alias}`) "
            f"is already bound to <#{result.rotation.channel_id}>."
        )
    return (
        f"Moved rotation **{escaped_name}** (`{result.rotation.alias}`) "
        f"from <#{result.previous_channel_id}> to <#{result.rotation.channel_id}>."
    )


def format_rotation_deleted_message(
    *,
    result: DeleteRotationResult,
    role_warnings: Sequence[PartyRoleWarningCode] = (),
) -> str:
    """Formats confirmation text after deleting a rotation."""
    escaped_name = escape_discord_text(text=result.rotation.name, escape_brackets=True)
    return _append_role_warnings(
        text=f"Deleted rotation **{escaped_name}** (`{result.rotation.alias}`).",
        warnings=role_warnings,
    )


def format_rotation_joined_message(
    *,
    result: JoinRotationResult,
    role_warnings: Sequence[PartyRoleWarningCode] = (),
) -> str:
    """Formats ephemeral confirmation text after self-joining a rotation roster."""
    escaped_name = escape_discord_text(text=result.rotation.name, escape_brackets=True)
    if result.primary_character_name:
        escaped_char = escape_discord_text(text=result.primary_character_name, escape_brackets=True)
        text = (
            f"Joined rotation **{escaped_name}** (`{result.rotation.alias}`) with active character **{escaped_char}**."
        )
    else:
        text = f"Joined rotation **{escaped_name}** (`{result.rotation.alias}`)."
    return _append_role_warnings(text=text, warnings=role_warnings)


def format_rotation_left_message(
    *,
    result: RemoveMemberResult,
    role_warnings: Sequence[PartyRoleWarningCode] = (),
) -> str:
    """Formats ephemeral confirmation text after leaving a rotation roster."""
    escaped_name = escape_discord_text(text=result.rotation.name, escape_brackets=True)
    parts: list[str] = [f"You left rotation **{escaped_name}** (`{result.rotation.alias}`)."]
    if result.vacated_blocks:
        block_count = len(result.vacated_blocks)
        block_noun = pluralize(count=block_count, singular="block")
        parts.append(f"Freed {block_count} scheduled {block_noun}.")
    return _append_role_warnings(text=" ".join(parts), warnings=role_warnings)


def format_rotation_members_added_message(
    *,
    result: AddMembersResult,
    role_warnings: Sequence[PartyRoleWarningCode] = (),
) -> str:
    """Formats summary text after single or batch roster additions, including skipped targets."""
    escaped_name = escape_discord_text(text=result.rotation.name, escape_brackets=True)
    lines: list[str] = []

    if result.added_user_ids:
        added_parts: list[str] = []
        for uid in result.added_user_ids:
            char_name = result.active_character_names.get(uid)
            if char_name:
                escaped_char = escape_discord_text(text=char_name, escape_brackets=True)
                added_parts.append(f"<@{uid}> (**{escaped_char}**)")
            else:
                added_parts.append(f"<@{uid}>")
        lines.append(
            f"Added {format_english_list(items=added_parts)} to **{escaped_name}** (`{result.rotation.alias}`)."
        )
    elif result.already_member_user_ids and not result.ineligible_members:
        already_list = format_english_list(items=[f"<@{uid}>" for uid in result.already_member_user_ids])
        verb = "is" if len(result.already_member_user_ids) == 1 else "are"
        lines.append(f"{already_list} {verb} already on the roster of **{escaped_name}** (`{result.rotation.alias}`).")
        return _append_role_warnings(text="\n".join(lines), warnings=role_warnings)
    else:
        lines.append(f"No members were added to **{escaped_name}** (`{result.rotation.alias}`).")

    if result.already_member_user_ids:
        already_list = format_english_list(items=[f"<@{uid}>" for uid in result.already_member_user_ids])
        lines.append(f"Already on roster: {already_list}.")

    if result.ineligible_members:
        skipped_rows: list[str] = []
        for detail in result.ineligible_members:
            reasons = format_english_list(
                items=[
                    format_rotation_eligibility_failure(failure=failure, for_self=False)
                    for failure in dict.fromkeys(detail.failures)
                ]
            )
            skipped_rows.append(f"• <@{detail.user_id}>: {reasons}")
        lines.append("Skipped (ineligible):\n" + "\n".join(skipped_rows))

    return _append_role_warnings(text="\n".join(lines), warnings=role_warnings)


def format_rotation_member_removed_message(
    *,
    result: RemoveMemberResult,
    role_warnings: Sequence[PartyRoleWarningCode] = (),
) -> str:
    """Formats confirmation text after removing a member from a rotation roster."""
    escaped_name = escape_discord_text(text=result.rotation.name, escape_brackets=True)
    parts: list[str] = [f"Removed <@{result.removed_user_id}> from **{escaped_name}** (`{result.rotation.alias}`)."]
    if result.vacated_blocks:
        block_count = len(result.vacated_blocks)
        block_noun = pluralize(count=block_count, singular="block")
        parts.append(f"Freed {block_count} scheduled {block_noun}.")
    return _append_role_warnings(text=" ".join(parts), warnings=role_warnings)


def format_rotation_leaders_promoted_message(*, result: PromoteLeadersResult) -> str:
    """Formats confirmation text after promoting members to rotation leader."""
    escaped_name = escape_discord_text(text=result.rotation.name, escape_brackets=True)
    if not result.promoted_user_ids:
        skipped_mentions = format_english_list(items=[f"<@{uid}>" for uid in result.skipped_leader_ids])
        is_single = len(result.skipped_leader_ids) == 1
        verb = "is" if is_single else "are"
        role_phrase = "a rotation leader" if is_single else "rotation leaders"
        return f"{skipped_mentions} {verb} already {role_phrase} of **{escaped_name}** (`{result.rotation.alias}`)."

    promoted_mentions = format_english_list(items=[f"<@{uid}>" for uid in result.promoted_user_ids])
    parts: list[str] = [f"Promoted {promoted_mentions} to leader of **{escaped_name}** (`{result.rotation.alias}`)."]
    if result.skipped_leader_ids:
        skipped_mentions = format_english_list(items=[f"<@{uid}>" for uid in result.skipped_leader_ids])
        leader_noun = pluralize(count=len(result.skipped_leader_ids), singular="leader")
        parts.append(f"(Already {leader_noun}: {skipped_mentions}.)")
    return " ".join(parts)


def format_rotation_leaders_demoted_message(*, result: DemoteLeadersResult) -> str:
    """Formats confirmation text after removing rotation leader status."""
    escaped_name = escape_discord_text(text=result.rotation.name, escape_brackets=True)
    if not result.demoted_user_ids:
        skipped_mentions = format_english_list(items=[f"<@{uid}>" for uid in result.skipped_non_leader_ids])
        is_single = len(result.skipped_non_leader_ids) == 1
        verb = "is" if is_single else "are"
        role_phrase = "a rotation leader" if is_single else "rotation leaders"
        return f"{skipped_mentions} {verb} not {role_phrase} of **{escaped_name}** (`{result.rotation.alias}`)."

    demoted_mentions = format_english_list(items=[f"<@{uid}>" for uid in result.demoted_user_ids])
    parts: list[str] = [f"Demoted {demoted_mentions} from leader of **{escaped_name}** (`{result.rotation.alias}`)."]
    if result.skipped_non_leader_ids:
        skipped_mentions = format_english_list(items=[f"<@{uid}>" for uid in result.skipped_non_leader_ids])
        leader_noun = pluralize(count=len(result.skipped_non_leader_ids), singular="leader")
        parts.append(f"(Not {leader_noun}: {skipped_mentions}.)")
    if result.became_leaderless:
        parts.append(ROTATION_BECAME_LEADERLESS_NOTICE)
    return " ".join(parts)


def format_rotation_team_added_message(*, result: CreateTeamResult) -> str:
    """Formats confirmation text after adding a team to a rotation."""
    escaped_team = escape_discord_text(text=result.team.name, escape_brackets=True)
    escaped_rot = escape_discord_text(text=result.rotation.name, escape_brackets=True)
    return f"Added team **{escaped_team}** to **{escaped_rot}** (`{result.rotation.alias}`)."


def format_rotation_team_renamed_message(*, result: RenameTeamResult) -> str:
    """Formats confirmation text after renaming a rotation team."""
    escaped_team = escape_discord_text(text=result.team.name, escape_brackets=True)
    escaped_rot = escape_discord_text(text=result.rotation.name, escape_brackets=True)
    if not result.changed:
        return f"Team **{escaped_team}** in **{escaped_rot}** (`{result.rotation.alias}`) already has that name."
    escaped_prev = escape_discord_text(text=result.previous_name, escape_brackets=True)
    return f"Renamed team **{escaped_prev}** to **{escaped_team}** in **{escaped_rot}** (`{result.rotation.alias}`)."


def format_rotation_team_deleted_message(*, result: DeleteTeamResult) -> str:
    """Formats confirmation text after deleting a rotation team."""
    escaped_team = escape_discord_text(text=result.deleted_team.name, escape_brackets=True)
    escaped_rot = escape_discord_text(text=result.rotation.name, escape_brackets=True)
    if result.deleted_slot_count > 0:
        slot_noun = pluralize(count=result.deleted_slot_count, singular="slot")
        return (
            f"Removed team **{escaped_team}** ({result.deleted_slot_count} {slot_noun}) "
            f"from **{escaped_rot}** (`{result.rotation.alias}`)."
        )
    return f"Removed team **{escaped_team}** from **{escaped_rot}** (`{result.rotation.alias}`)."


def format_rotation_slot_added_message(*, result: CreateSlotResult) -> str:
    """Formats confirmation text after adding a slot to a rotation team."""
    escaped_slot = escape_discord_text(text=result.slot.name, escape_brackets=True)
    escaped_team = escape_discord_text(text=result.team.name, escape_brackets=True)
    escaped_rot = escape_discord_text(text=result.rotation.name, escape_brackets=True)
    return f"Added slot **{escaped_slot}** to team **{escaped_team}** in **{escaped_rot}** (`{result.rotation.alias}`)."


def format_rotation_slot_renamed_message(*, result: RenameSlotResult) -> str:
    """Formats confirmation text after renaming a rotation slot."""
    escaped_slot = escape_discord_text(text=result.slot.name, escape_brackets=True)
    escaped_team = escape_discord_text(text=result.team.name, escape_brackets=True)
    if not result.changed:
        return f"Slot **{escaped_slot}** in team **{escaped_team}** already has that name."
    escaped_prev = escape_discord_text(text=result.previous_name, escape_brackets=True)
    return f"Renamed slot **{escaped_prev}** to **{escaped_slot}** in team **{escaped_team}**."


def format_rotation_slot_deleted_message(*, result: DeleteSlotResult) -> str:
    """Formats confirmation text after deleting a rotation slot."""
    escaped_slot = escape_discord_text(text=result.deleted_slot.name, escape_brackets=True)
    escaped_team = escape_discord_text(text=result.team.name, escape_brackets=True)
    escaped_rot = escape_discord_text(text=result.rotation.name, escape_brackets=True)
    return (
        f"Removed slot **{escaped_slot}** from team **{escaped_team}** in "
        f"**{escaped_rot}** (`{result.rotation.alias}`)."
    )


def format_rotation_slot_priorities_updated_message(*, result: UpdateSlotPrioritiesResult) -> str:
    """Formats confirmation text after updating a slot's priority member pool."""
    escaped_slot = escape_discord_text(text=result.slot.name, escape_brackets=True)
    escaped_team = escape_discord_text(text=result.team.name, escape_brackets=True)
    if not result.priority_user_ids:
        return f"Cleared priority members for slot **{escaped_slot}** in team **{escaped_team}**."
    mentions = format_english_list(items=[f"<@{uid}>" for uid in result.priority_user_ids])
    return (
        f"Updated priority members for slot **{escaped_slot}** in team **{escaped_team}** "
        f"({len(result.priority_user_ids)}/{MAX_SLOT_PRIORITIES}): {mentions}."
    )


def format_rotation_skipped_seed_warnings(
    *,
    warnings: Sequence[SkippedSeedWarning],
    max_chars: int | None = MAX_SKIPPED_SEED_WARNINGS_CHARS,
    max_team_name_length: int = ROTATION_TEAM_NAME_MAX_LENGTH,
    max_slot_name_length: int = ROTATION_SLOT_NAME_MAX_LENGTH,
    include_eligibility_details: bool = True,
    has_multiple_teams: bool = True,
) -> str | None:
    """Formats non-blocking skipped-seed warnings bounded to `max_chars` with a summary tail."""
    if not warnings:
        return None
    if max_chars is not None and max_chars <= 0:
        return None

    lines = [
        _format_skipped_seed_line(
            warning=warning,
            max_team_name_length=max_team_name_length,
            max_slot_name_length=max_slot_name_length,
            include_eligibility_details=include_eligibility_details,
            has_multiple_teams=has_multiple_teams,
        )
        for warning in warnings
    ]
    return format_bounded_bullet_section(
        heading="### Skipped Assignments",
        lines=lines,
        max_chars=max_chars,
        item_singular="skipped assignment",
    )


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
