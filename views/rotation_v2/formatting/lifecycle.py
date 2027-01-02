"""Formatting helpers for rotation v2 start and stop public announcement cards."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import assert_never
from uuid import UUID

from data.rotation_v2.constants import (
    ROTATION_SLOT_NAME_MAX_LENGTH,
    ROTATION_TEAM_NAME_MAX_LENGTH,
    RotationStatus,
)
from data.rotation_v2.types import RotationRecord
from services.rotation_v2.constants import RotationStopReason
from services.rotation_v2.lifecycle import AcceptedSeedShift, StartRotationResult, StopRotationResult
from utils.discord_text import format_bounded_discord_text, format_discord_timestamp
from views.components import MAX_DISCORD_ALLOWED_USER_MENTIONS
from views.rotation_v2.formatting.common import (
    MAX_COMPACT_START_MENTIONS_CHARS,
    MAX_LAYOUT_VIEW_TEXT_CHARS,
    MAX_ROTATION_INLINE_SLOTS,
    format_rotation_card_heading,
    pluralize,
    sum_section_chars,
    truncate_section_to_budget,
)
from views.rotation_v2.formatting.notices import format_rotation_skipped_seed_warnings


@dataclass(frozen=True, slots=True)
class RotationStartedSections:
    """Pre-budgeted TextDisplay sections and pingable user IDs for the public start card."""

    header_text: str
    assignments_text: str
    warnings_text: str | None
    mention_user_ids: tuple[int, ...]


def _group_accepted_seeds_by_team(
    *,
    seeds: Sequence[AcceptedSeedShift],
) -> list[tuple[str, list[AcceptedSeedShift]]]:
    """Groups accepted pre-start seed shifts by team in deterministic sort order."""
    ordered = sorted(
        seeds,
        key=lambda item: (item.team_name.lower(), item.slot.team_id, item.slot.sort_order, item.slot.id),
    )
    groups: dict[UUID, tuple[str, list[AcceptedSeedShift]]] = {}
    for seed in ordered:
        if seed.slot.team_id not in groups:
            groups[seed.slot.team_id] = (seed.team_name, [])
        groups[seed.slot.team_id][1].append(seed)
    return list(groups.values())


def _format_stop_reason_note(*, reason: RotationStopReason) -> str:
    """Returns a user-facing explanation matching why the rotation transitioned to stopped."""
    match reason:
        case RotationStopReason.MANUAL:
            return "Rotation stopped manually."
        case RotationStopReason.CHANNEL_DELETED:
            return "Auto-stopped because the bound channel or thread was deleted."
        case RotationStopReason.CHANNEL_LOCKED:
            return "Auto-stopped because the bound thread was locked."
        case RotationStopReason.MISSING_PERMISSIONS:
            return "Auto-stopped because I lost permission to view or send messages in the bound channel."
        case _ as unreachable:
            assert_never(unreachable)


def _format_bounded_holder_mentions(
    *,
    mention_user_ids: Sequence[int],
    max_chars: int | None,
    max_mentions: int = MAX_DISCORD_ALLOWED_USER_MENTIONS,
) -> tuple[str, tuple[int, ...]]:
    """Formats the compact `Starting Holders` mention line and returns rendered user IDs."""
    deduped = tuple(dict.fromkeys(mention_user_ids))
    if not deduped:
        return "", ()

    prefix = "**Starting Holders:** "
    total_count = len(deduped)
    eligible = deduped[:max_mentions]

    if max_chars is None:
        mentions_text = ", ".join(f"<@{uid}>" for uid in eligible)
        omitted = total_count - len(eligible)
        suffix = f" (+{omitted} more)" if omitted > 0 else ""
        return f"{prefix}{mentions_text}{suffix}", eligible

    if max_chars <= len(prefix):
        return "", ()

    # Greedily add mentions while reserving room for a `(+N more)` tail when truncated.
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
        holder_noun = pluralize(count=total_count, singular="holder")
        fallback = f"{prefix}{total_count} starting {holder_noun}"
        if len(fallback) <= max_chars:
            return fallback, ()
        return "", ()

    mentions_text = ", ".join(f"<@{uid}>" for uid in included)
    omitted = total_count - len(included)
    suffix = f" (+{omitted} more)" if omitted > 0 else ""
    return f"{prefix}{mentions_text}{suffix}", tuple(included)


def _format_start_assignments_with_mentions(
    *,
    result: StartRotationResult,
    has_multiple_teams: bool,
    max_team_name_length: int = ROTATION_TEAM_NAME_MAX_LENGTH,
    max_slot_name_length: int = ROTATION_SLOT_NAME_MAX_LENGTH,
    max_mentions_chars: int | None = MAX_COMPACT_START_MENTIONS_CHARS,
    max_total_chars: int | None = None,
) -> tuple[str, tuple[int, ...]]:
    """Formats starting seed holders inline or compactly and returns pingable mention IDs."""
    seed_user_ids = tuple(dict.fromkeys(seed.user_id for seed in result.accepted_seeds))
    imminent_open_count = len(result.opened_fills)

    if not result.accepted_seeds:
        if result.has_imminent_open_gaps:
            if imminent_open_count > 0:
                slot_noun = pluralize(count=imminent_open_count, singular="opening")
                verb = "is" if imminent_open_count == 1 else "are"
                return (
                    f"### Starting Shifts\n*No pre-assigned holders. "
                    f"{imminent_open_count} {slot_noun} starting now or soon {verb} open for claims below.*",
                    (),
                )
            return (
                "### Starting Shifts\n*No pre-assigned holders. Openings starting now or soon are open for claims.*",
                (),
            )
        return "### Starting Shifts\n*No pre-assigned holders. The auto-scheduler filled upcoming blocks.*", ()

    grouped = _group_accepted_seeds_by_team(seeds=result.accepted_seeds)
    if len(result.accepted_seeds) <= MAX_ROTATION_INLINE_SLOTS:
        lines: list[str] = ["### Starting Shifts"]
        for team_name, team_seeds in grouped:
            if has_multiple_teams:
                escaped_team = format_bounded_discord_text(
                    text=team_name,
                    max_length=max_team_name_length,
                    escape_brackets=True,
                )
                lines.append(f"**{escaped_team}**")
            for seed in team_seeds:
                escaped_slot = format_bounded_discord_text(
                    text=seed.slot.name,
                    max_length=max_slot_name_length,
                    escape_brackets=True,
                )
                end_ts = format_discord_timestamp(timestamp=seed.end_utc, style="t")
                lines.append(f"• **{escaped_slot}** - <@{seed.user_id}> (until {end_ts})")
        if result.has_imminent_open_gaps:
            lines.append("-# Unassigned slots starting now or soon are open for claims on the board below.")
        rendered_mentions = seed_user_ids[:MAX_DISCORD_ALLOWED_USER_MENTIONS]
        return "\n".join(lines), rendered_mentions

    team_lines: list[str] = ["### Starting Shifts"]
    for team_name, team_seeds in grouped:
        escaped_team = format_bounded_discord_text(
            text=team_name,
            max_length=max_team_name_length,
            escape_brackets=True,
        )
        shift_noun = pluralize(count=len(team_seeds), singular="shift")
        team_lines.append(f"• **{escaped_team}** - {len(team_seeds)} active {shift_noun}")
    if result.has_imminent_open_gaps:
        team_lines.append("-# Unassigned slots starting now or soon are open for claims on the board below.")

    team_section = "\n".join(team_lines)
    mention_budget = (
        max(0, max_total_chars - len(team_section) - 1) if max_total_chars is not None else max_mentions_chars
    )
    holders_line, rendered_mentions = _format_bounded_holder_mentions(
        mention_user_ids=seed_user_ids,
        max_chars=mention_budget,
    )
    if not holders_line:
        return team_section, rendered_mentions
    return f"{team_section}\n{holders_line}", rendered_mentions


def format_rotation_started_header(*, rotation: RotationRecord) -> str:
    """Formats the title and start/horizon metadata for the public start announcement."""
    heading = format_rotation_card_heading(
        title="Rotation Started",
        alias=rotation.alias,
        name=rotation.name,
        status=RotationStatus.RUNNING,
    )
    meta_parts: list[str] = []
    if rotation.started_at is not None:
        started_ts = format_discord_timestamp(timestamp=rotation.started_at, style="t")
        started_rel = format_discord_timestamp(timestamp=rotation.started_at, style="R")
        meta_parts.append(f"Started {started_ts} ({started_rel})")
    if rotation.horizon_end_utc is not None:
        horizon_ts = format_discord_timestamp(timestamp=rotation.horizon_end_utc, style="f")
        meta_parts.append(f"Schedule through {horizon_ts}")
    if not meta_parts:
        return heading
    return f"{heading}\n-# {' • '.join(meta_parts)}"


def build_rotation_started_sections(
    *,
    result: StartRotationResult,
    has_multiple_teams: bool | None = None,
) -> RotationStartedSections:
    """Builds `(header, assignments, warnings)` sections guaranteed strictly under 4,000 characters."""
    budget = MAX_LAYOUT_VIEW_TEXT_CHARS - 1
    if has_multiple_teams is None:
        distinct_teams = {seed.slot.team_id for seed in result.accepted_seeds} | {
            warn.slot.team_id for warn in result.skipped_seeds
        }
        resolved_multi_team = len(distinct_teams) > 1
    else:
        resolved_multi_team = has_multiple_teams

    header_text = format_rotation_started_header(rotation=result.rotation)
    seed_user_ids = tuple(dict.fromkeys(seed.user_id for seed in result.accepted_seeds))

    # Step 1: Try full unbounded names, mentions, and skipped-seed details.
    assignments_text, rendered_mentions = _format_start_assignments_with_mentions(
        result=result,
        has_multiple_teams=resolved_multi_team,
        max_mentions_chars=None,
    )
    warnings_text = format_rotation_skipped_seed_warnings(
        warnings=result.skipped_seeds,
        max_chars=None,
        has_multiple_teams=resolved_multi_team,
    )
    if sum_section_chars(sections=(header_text, assignments_text, warnings_text)) < MAX_LAYOUT_VIEW_TEXT_CHARS:
        return RotationStartedSections(
            header_text=header_text,
            assignments_text=assignments_text,
            warnings_text=warnings_text,
            mention_user_ids=rendered_mentions,
        )

    # Step 2: Progressively tighten team/slot caps to balance starting holders and warnings.
    remaining_after_header = max(0, budget - len(header_text))
    target_warnings_budget = (
        min(len(warnings_text or ""), max(300, remaining_after_header // 4)) if result.skipped_seeds else 0
    )
    assignments_budget = max(0, remaining_after_header - target_warnings_budget)
    is_compact = len(result.accepted_seeds) > MAX_ROTATION_INLINE_SLOTS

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
            result=result,
            has_multiple_teams=resolved_multi_team,
            max_team_name_length=team_cap,
            max_slot_name_length=slot_cap,
            max_total_chars=assignments_budget,
        )
        if len(assignments_text) > assignments_budget:
            continue
        if is_compact and seed_user_ids and not rendered_mentions and team_cap > 8:
            continue

        remaining_for_warnings = max(0, remaining_after_header - len(assignments_text))
        warnings_text = (
            format_rotation_skipped_seed_warnings(
                warnings=result.skipped_seeds,
                max_chars=remaining_for_warnings,
                max_team_name_length=min(team_cap, 24),
                max_slot_name_length=min(slot_cap, 18),
                include_eligibility_details=(remaining_for_warnings >= 500),
                has_multiple_teams=resolved_multi_team,
            )
            if result.skipped_seeds
            else None
        )
        if sum_section_chars(sections=(header_text, assignments_text, warnings_text)) < MAX_LAYOUT_VIEW_TEXT_CHARS:
            return RotationStartedSections(
                header_text=header_text,
                assignments_text=assignments_text,
                warnings_text=warnings_text,
                mention_user_ids=rendered_mentions,
            )

    # Step 3: Final safety clamp so total content stays strictly below 4,000 characters.
    warnings_budget = max(0, remaining_after_header // 4) if result.skipped_seeds else 0
    warnings_text = (
        format_rotation_skipped_seed_warnings(
            warnings=result.skipped_seeds,
            max_chars=warnings_budget,
            max_team_name_length=12,
            max_slot_name_length=10,
            include_eligibility_details=False,
            has_multiple_teams=resolved_multi_team,
        )
        if result.skipped_seeds
        else None
    )
    if warnings_text is not None and len(warnings_text) > warnings_budget:
        warnings_text = truncate_section_to_budget(text=warnings_text, max_chars=warnings_budget) or None

    assignments_limit = max(0, budget - len(header_text) - len(warnings_text or ""))
    assignments_text = truncate_section_to_budget(text=assignments_text, max_chars=assignments_limit)

    surviving_mentions = tuple(uid for uid in seed_user_ids if f"<@{uid}>" in assignments_text)[
        :MAX_DISCORD_ALLOWED_USER_MENTIONS
    ]
    return RotationStartedSections(
        header_text=header_text,
        assignments_text=assignments_text,
        warnings_text=warnings_text,
        mention_user_ids=surviving_mentions,
    )


def format_rotation_stopped_card(*, result: StopRotationResult) -> str:
    """Formats the non-pinging public card when a running rotation stops manually or automatically."""
    heading = format_rotation_card_heading(
        title="Rotation Stopped",
        alias=result.rotation.alias,
        name=result.rotation.name,
        status=RotationStatus.STOPPED,
    )
    closed_count = len(result.closed_sessions)
    checkin_count = len(result.cancelled_checkin_ids)
    fill_count = len(result.cancelled_fill_ids)

    session_noun = pluralize(count=closed_count, singular="session")
    block_noun = pluralize(count=result.deleted_block_count, singular="block")
    lines: list[str] = [
        heading,
        f"-# {_format_stop_reason_note(reason=result.reason)}",
        "",
        (
            f"• Ended **{closed_count}** active playtime {session_noun} and freed "
            f"**{result.deleted_block_count}** scheduled {block_noun}."
        ),
    ]
    if checkin_count > 0:
        checkin_noun = pluralize(count=checkin_count, singular="check-in")
        lines.append(f"• Cancelled **{checkin_count}** pending {checkin_noun}.")
    if fill_count > 0:
        fill_noun = pluralize(count=fill_count, singular="cover search", plural="cover searches")
        lines.append(f"• Cancelled **{fill_count}** active {fill_noun}.")
    lines.append(
        "-# Teams, slots, priorities, roster, leaders, and playtime totals were preserved. "
        "Run `/rotation start` to resume."
    )
    return "\n".join(lines)
