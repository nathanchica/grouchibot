"""Shared parsing, contiguous shift traversal, and returning-tail helpers for rotation v2."""

import math
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, assert_never
from uuid import UUID
from zoneinfo import ZoneInfo

from data.common.validators import ensure_utc_datetime
from data.rotation_v2.constants import (
    BLOCK_DURATION_SECONDS,
    RotationBlockState,
    RotationPlaytimeEndReason,
    RotationWakeKind,
)
from data.rotation_v2.grid import BLOCK_STEP, ceil_30m, floor_30m, require_30m_grid
from data.rotation_v2.protocols import RotationUnitOfWork
from data.rotation_v2.types import (
    RotationBlockRecord,
    RotationPlaytimeSessionRecord,
    RotationRecord,
    RotationSlotRecord,
)
from data.rotation_v2.validators import GetBlocksInput, GetRotationInput, UpdateBlocksStateInput
from services.availability.find_parser import parse_availability_find_time
from services.rotation_v2.constants import (
    CHECKIN_LEAD_MINUTES,
    MAX_SHIFT_BLOCKS,
    MAX_SHIFT_DURATION_HOURS,
    MAX_SHIFT_DURATION_SECONDS,
    MAX_SHIFT_SPAN,
)
from services.rotation_v2.effects import SchedulerWakeEffect
from services.rotation_v2.eligibility import LoadedSchedulingCandidates
from services.rotation_v2.errors import RotationDurationErrorReason, RotationV2ServiceError
from services.rotation_v2.grid import compute_auto_schedule_start_utc, order_slots_with_teams
from services.rotation_v2.playtime import close_playtime_session_in_uow, trace_session_continuity
from services.rotation_v2.scheduling import PreloadedRotationCandidates
from utils.duration import DurationErrorCode, InvalidDurationError, parse_duration
from utils.validation import is_strict_int

_CHECKIN_LEAD_DELTA: Final[timedelta] = timedelta(minutes=CHECKIN_LEAD_MINUTES)
_MIN_COVER_DURATION_SECONDS: Final[int] = 60


@dataclass(frozen=True, slots=True)
class ParsedRotationWhen:
    """Parsed rotation `<when>` timestamp paired with its snapped 30-minute block start."""

    target_utc: datetime
    block_start_utc: datetime
    is_now: bool

    def __post_init__(self) -> None:
        """Normalizes `target_utc` and verifies `block_start_utc` is aligned to the UTC 30m grid."""
        object.__setattr__(self, "target_utc", ensure_utc_datetime(self.target_utc))
        object.__setattr__(
            self,
            "block_start_utc",
            require_30m_grid(value=self.block_start_utc, field_name="block_start_utc"),
        )


@dataclass(frozen=True, slots=True)
class ParsedCoverDuration:
    """Parsed cover duration representing either `all` remaining shift blocks or `1..36` blocks."""

    block_count: int | None
    cover_all: bool

    def __post_init__(self) -> None:
        """Requires either `cover_all=True` with no count or a strict block count within `1..MAX_SHIFT_BLOCKS`."""
        if self.cover_all:
            if self.block_count is not None:
                raise ValueError("block_count must be None when cover_all is True")
            return
        if self.block_count is None or not is_strict_int(self.block_count):
            raise ValueError("block_count must be a positive integer when cover_all is False")
        if not (1 <= self.block_count <= MAX_SHIFT_BLOCKS):
            raise ValueError(f"block_count must be between 1 and {MAX_SHIFT_BLOCKS}")


def _is_now_token(raw_when: str | None) -> bool:
    """Returns True when `raw_when` is omitted, blank, or explicitly `now`."""
    if raw_when is None:
        return True
    cleaned = " ".join(raw_when.strip().split()).lower()
    return not cleaned or cleaned == "now"


def _is_relative_in_token(raw_text: str) -> bool:
    """Returns True when `raw_text` uses a relative `in <duration>` offset expression."""
    lowered = " ".join(raw_text.strip().split()).lower()
    return lowered == "in" or lowered.startswith("in ")


def _is_until_token(raw_duration: str | None) -> bool:
    """Returns True when `raw_duration` starts with the `until` keyword."""
    if raw_duration is None:
        return False
    lowered = " ".join(raw_duration.strip().split()).lower()
    return lowered == "until" or lowered.startswith("until ")


def _map_invalid_duration_error(
    *,
    err: InvalidDurationError,
    cleaned_raw: str,
) -> RotationV2ServiceError:
    """Translates a shared `InvalidDurationError` into a typed rotation v2 domain error."""
    match err.code:
        case DurationErrorCode.MISSING:
            return RotationV2ServiceError.invalid_duration(
                reason=RotationDurationErrorReason.MISSING,
                raw_value=cleaned_raw,
                max_hours=MAX_SHIFT_DURATION_HOURS,
            )
        case DurationErrorCode.MISSING_UNIT:
            return RotationV2ServiceError.invalid_duration(
                reason=RotationDurationErrorReason.MISSING_UNIT,
                raw_value=err.context.raw_value or cleaned_raw,
                max_hours=MAX_SHIFT_DURATION_HOURS,
            )
        case DurationErrorCode.UNPARSEABLE:
            return RotationV2ServiceError.invalid_duration(
                reason=RotationDurationErrorReason.UNPARSEABLE,
                raw_value=err.context.raw_value or cleaned_raw,
                max_hours=MAX_SHIFT_DURATION_HOURS,
            )
        case DurationErrorCode.NON_POSITIVE:
            return RotationV2ServiceError.invalid_duration(
                reason=RotationDurationErrorReason.NON_POSITIVE,
                raw_value=cleaned_raw,
                max_hours=MAX_SHIFT_DURATION_HOURS,
            )
        case DurationErrorCode.TOO_SHORT:
            return RotationV2ServiceError.invalid_duration(
                reason=RotationDurationErrorReason.TOO_SHORT,
                raw_value=cleaned_raw,
                max_hours=MAX_SHIFT_DURATION_HOURS,
            )
        case DurationErrorCode.TOO_LONG:
            return RotationV2ServiceError.shift_duration_exceeded(max_hours=MAX_SHIFT_DURATION_HOURS)
        case _ as unreachable:
            assert_never(unreachable)


def scoped_preload_candidates(
    *,
    preloaded: PreloadedRotationCandidates | None,
    rotation_id: UUID,
) -> LoadedSchedulingCandidates | None:
    """Returns preloaded candidates only when they belong to `rotation_id`."""
    if preloaded is not None and preloaded.rotation_id == rotation_id:
        return preloaded.candidates
    return None


async def load_slot_meta_map_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    rotation_id: UUID,
) -> dict[UUID, tuple[str, RotationSlotRecord]]:
    """Loads ordered `(team_name, slot)` metadata indexed by `slot_id`."""
    teams = await uow.structure.list_teams(server_id=server_id, rotation_id=rotation_id)
    slots = await uow.structure.list_slots(server_id=server_id, rotation_id=rotation_id)
    return {slot.id: (team.name, slot) for team, slot in order_slots_with_teams(teams=teams, slots=slots)}


async def require_slot_meta_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    rotation_id: UUID,
    slot_id: UUID,
    alias: str,
) -> tuple[str, RotationSlotRecord]:
    """Loads `(team_name, slot)` for `slot_id`, raising `SLOT_NOT_FOUND` if missing."""
    slot_meta = await load_slot_meta_map_in_uow(uow=uow, server_id=server_id, rotation_id=rotation_id)
    found = slot_meta.get(slot_id)
    if found is None:
        raise RotationV2ServiceError.slot_not_found(slot_id=slot_id, alias=alias)
    return found


def validate_locked_rotation_server(
    *,
    locked_rotation: RotationRecord,
    server_id: int,
) -> None:
    """Ensures `locked_rotation` belongs to `server_id`."""
    if locked_rotation.server_id != server_id:
        raise ValueError(
            f"locked_rotation ({locked_rotation.server_id}, {locked_rotation.id}) does not match server ({server_id})"
        )


def needs_timezone_for_cover_inputs(
    *,
    raw_when: str | None,
    raw_duration: str | None,
) -> bool:
    """Returns False when cover inputs do not reference wall-clock times (e.g. `now` + `1h` or `all`)."""
    return not _is_now_token(raw_when) or _is_until_token(raw_duration)


def parse_rotation_when(
    *,
    raw_when: str | None,
    now_utc: datetime,
    timezone: str | ZoneInfo | None,
) -> ParsedRotationWhen:
    """Parses a rotation `<when>` input and snaps it down to the containing 30-minute UTC block."""
    now = ensure_utc_datetime(now_utc)
    if _is_now_token(raw_when):
        return ParsedRotationWhen(
            target_utc=now,
            block_start_utc=floor_30m(ts=now),
            is_now=True,
        )
    if timezone is None:
        raise ValueError("timezone is required when raw_when is not 'now'")

    assert raw_when is not None
    # Relative offsets (e.g. "in 45m") anchor at the real current instant.
    # Absolute clock/date times anchor at floor_30m(now) so typing "8:00" or "8:10" during
    # the 8:00-8:30 block targets today's active 8:00 block instead of wrapping to tomorrow.
    anchor = now if _is_relative_in_token(raw_when) else floor_30m(ts=now)
    parsed = parse_availability_find_time(
        raw_when=raw_when,
        now_utc=anchor,
        timezone=timezone,
    )
    return ParsedRotationWhen(
        target_utc=parsed.target_utc,
        block_start_utc=floor_30m(ts=parsed.target_utc),
        is_now=parsed.is_now,
    )


def parse_cover_duration(
    *,
    raw_duration: str | None,
    start_block_utc: datetime,
    timezone: str | ZoneInfo | None = None,
) -> ParsedCoverDuration:
    """Parses a cover `[duration]` (`1h`, `60m`, `until 9:00`, `all`, or omitted for 1 block)."""
    start_block = require_30m_grid(value=start_block_utc, field_name="start_block_utc")
    if raw_duration is None or not raw_duration.strip():
        return ParsedCoverDuration(block_count=1, cover_all=False)

    cleaned = " ".join(raw_duration.strip().split())
    lowered = cleaned.lower()
    if lowered == "all":
        return ParsedCoverDuration(block_count=None, cover_all=True)

    # Handle "until <clock/date>" by resolving relative to start_block_utc so midnight crossings
    # like 23:00 until 1:00 land on the next day cleanly.
    if lowered == "until" or lowered.startswith("until "):
        payload = cleaned[5:].strip()
        if not payload or _is_now_token(payload) or _is_relative_in_token(payload):
            raise RotationV2ServiceError.invalid_duration(
                reason=RotationDurationErrorReason.INVALID_UNTIL,
                raw_value=cleaned,
                max_hours=MAX_SHIFT_DURATION_HOURS,
            )
        if timezone is None:
            raise ValueError("timezone is required when raw_duration uses 'until'")
        parsed_end = parse_availability_find_time(
            raw_when=payload,
            now_utc=start_block,
            timezone=timezone,
        )
        if parsed_end.target_utc <= start_block:
            raise RotationV2ServiceError.invalid_duration(
                reason=RotationDurationErrorReason.NON_POSITIVE,
                raw_value=cleaned,
                max_hours=MAX_SHIFT_DURATION_HOURS,
            )
        end_block = ceil_30m(ts=parsed_end.target_utc)
        block_count = (end_block - start_block) // BLOCK_STEP
        if block_count > MAX_SHIFT_BLOCKS:
            raise RotationV2ServiceError.shift_duration_exceeded(max_hours=MAX_SHIFT_DURATION_HOURS)
        return ParsedCoverDuration(block_count=block_count, cover_all=False)

    # Relative cover durations round UP to whole 30-minute blocks (e.g. 31-59m -> 2 blocks).
    try:
        delta = parse_duration(
            raw_duration=cleaned,
            min_seconds=_MIN_COVER_DURATION_SECONDS,
            max_seconds=MAX_SHIFT_DURATION_SECONDS,
        )
    except InvalidDurationError as err:
        raise _map_invalid_duration_error(err=err, cleaned_raw=cleaned) from err

    block_count = math.ceil(int(delta.total_seconds()) / BLOCK_DURATION_SECONDS)
    if block_count > MAX_SHIFT_BLOCKS:
        raise RotationV2ServiceError.shift_duration_exceeded(max_hours=MAX_SHIFT_DURATION_HOURS)
    return ParsedCoverDuration(block_count=max(1, block_count), cover_all=False)


def parse_shift_duration_blocks(
    *,
    raw_duration: str | None,
    start_block_utc: datetime,
    timezone: str | ZoneInfo | None = None,
    default_blocks: int = 1,
) -> int:
    """Parses a fixed shift duration (relative round-up or `until`), rejecting `all`."""
    if not is_strict_int(default_blocks) or not (1 <= default_blocks <= MAX_SHIFT_BLOCKS):
        raise ValueError(f"default_blocks must be between 1 and {MAX_SHIFT_BLOCKS}")
    if raw_duration is None or not raw_duration.strip():
        return default_blocks

    cleaned = " ".join(raw_duration.strip().split())
    if cleaned.lower() == "all":
        raise RotationV2ServiceError.invalid_duration(
            reason=RotationDurationErrorReason.UNPARSEABLE,
            raw_value=cleaned,
            max_hours=MAX_SHIFT_DURATION_HOURS,
        )

    parsed = parse_cover_duration(
        raw_duration=cleaned,
        start_block_utc=start_block_utc,
        timezone=timezone,
    )
    assert parsed.block_count is not None
    return parsed.block_count


def parse_claim_duration_blocks(*, raw_duration: str) -> int:
    """Parses a claim duration, dropping partial overhangs beyond full 30-minute blocks."""
    cleaned = " ".join(raw_duration.strip().split())
    try:
        delta = parse_duration(
            raw_duration=cleaned,
            min_seconds=BLOCK_DURATION_SECONDS,
            max_seconds=MAX_SHIFT_DURATION_SECONDS,
        )
    except InvalidDurationError as err:
        raise _map_invalid_duration_error(err=err, cleaned_raw=cleaned) from err

    return int(delta.total_seconds()) // BLOCK_DURATION_SECONDS


def walk_contiguous_user_shift_blocks(
    *,
    blocks_by_start: Mapping[datetime, RotationBlockRecord],
    user_id: int,
    start_utc: datetime,
    allowed_states: Collection[RotationBlockState] | None = None,
    max_blocks: int = MAX_SHIFT_BLOCKS,
    stop_on_new_stint: bool = True,
) -> tuple[RotationBlockRecord, ...]:
    """Walks forward across contiguous blocks for `user_id`, stopping at gaps, state changes, or new stints."""
    cursor = require_30m_grid(value=start_utc, field_name="start_utc")
    if max_blocks < 1:
        raise ValueError("max_blocks must be at least 1")

    collected: list[RotationBlockRecord] = []
    while len(collected) < max_blocks:
        block = blocks_by_start.get(cursor)
        if block is None or block.user_id != user_id:
            break
        if allowed_states is not None and block.state not in allowed_states:
            break
        # Only stop on starts_new_stint after the opening block so a fresh stint head walks normally.
        if stop_on_new_stint and collected and block.starts_new_stint:
            break
        collected.append(block)
        cursor += BLOCK_STEP
    return tuple(collected)


def find_earliest_stint_end(
    *,
    slot_map: Mapping[datetime, RotationBlockRecord],
    user_id: int,
    stint_start_utc: datetime,
    stint_end_utc: datetime,
    horizon_end_utc: datetime,
) -> datetime:
    """Finds the next `PLAYTIME_BOUNDARY` timestamp after a newly started active stint."""
    cursor = stint_end_utc
    while cursor < horizon_end_utc:
        next_block = slot_map.get(cursor)
        if (
            next_block is None
            or next_block.user_id != user_id
            or next_block.state is RotationBlockState.UNCONFIRMED
            or next_block.starts_new_stint
        ):
            break
        cursor += BLOCK_STEP
    return max(stint_start_utc + BLOCK_STEP, cursor)


async def resolve_conflict_alias_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    locked_rotation: RotationRecord,
    conflict_rotation_id: UUID | None,
) -> str | None:
    """Looks up the conflicting rotation's alias for user-facing error context."""
    if conflict_rotation_id is None:
        return None
    if conflict_rotation_id == locked_rotation.id:
        return locked_rotation.alias
    other = await uow.rotations.get(GetRotationInput(server_id=server_id, rotation_id=conflict_rotation_id))
    return other.alias if other is not None else None


async def close_stale_session_at_continuity_end_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    rotation_id: UUID,
    session: RotationPlaytimeSessionRecord,
    slot_map: Mapping[datetime, RotationBlockRecord],
    lookback_start: datetime,
    current_block: datetime,
    now_utc: datetime,
) -> RotationPlaytimeSessionRecord:
    """Closes a stale un-reconciled session at its true continuity end so handoffs never over-credit."""
    if session.slot_id is None:
        return await close_playtime_session_in_uow(
            uow=uow,
            session=session,
            ended_at=min(now_utc, current_block),
            end_reason=RotationPlaytimeEndReason.SHIFT_ENDED,
        )
    session_floor = floor_30m(ts=ensure_utc_datetime(session.started_at))
    trace_map = slot_map
    if session_floor < lookback_start or not slot_map:
        fetch_start = min(session_floor, current_block)
        if fetch_start < current_block:
            session_blocks = await uow.schedule.get_blocks(
                GetBlocksInput(
                    rotation_id=rotation_id,
                    server_id=server_id,
                    start_utc=fetch_start,
                    end_utc=current_block,
                    slot_id=session.slot_id,
                )
            )
            trace_map = {
                **{ensure_utc_datetime(block.block_start_utc): block for block in session_blocks},
                **slot_map,
            }
    trace_keys = {(session.slot_id, tick): block for tick, block in trace_map.items()}
    natural_end, _ = trace_session_continuity(
        blocks_by_key=trace_keys,
        session=session,
        current_block=current_block,
        now_utc=now_utc,
    )
    return await close_playtime_session_in_uow(
        uow=uow,
        session=session,
        ended_at=natural_end,
        end_reason=RotationPlaytimeEndReason.SHIFT_ENDED,
    )


async def revert_returning_tail_to_unconfirmed_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    locked_rotation: RotationRecord,
    slot_id: UUID,
    user_id: int,
    tail_start_utc: datetime,
    now_utc: datetime,
) -> tuple[tuple[RotationBlockRecord, ...], tuple[SchedulerWakeEffect, ...]]:
    """Reverts a detached returning `CONFIRMED` tail to `UNCONFIRMED` when strictly beyond the imminent window."""
    tail_start = require_30m_grid(value=tail_start_utc, field_name="tail_start_utc")
    now = ensure_utc_datetime(now_utc)
    if locked_rotation.horizon_end_utc is None:
        return (), ()

    horizon_end = ensure_utc_datetime(locked_rotation.horizon_end_utc)
    if tail_start >= horizon_end:
        return (), ()

    read_end = min(horizon_end, tail_start + MAX_SHIFT_SPAN)
    slot_blocks = await uow.schedule.get_blocks(
        GetBlocksInput(
            rotation_id=locked_rotation.id,
            server_id=server_id,
            start_utc=tail_start,
            end_utc=read_end,
            slot_id=slot_id,
            user_id=user_id,
        )
    )
    if not slot_blocks:
        return (), ()

    blocks_by_start = {ensure_utc_datetime(block.block_start_utc): block for block in slot_blocks}
    # Walk the contiguous UNCONFIRMED/CONFIRMED run so a detached returning CONFIRMED tail
    # sitting behind an already-UNCONFIRMED block (e.g. after a middle-block release splits a
    # Needs Cover window) is reverted together with it instead of auto-starting unconfirmed.
    tail_run = walk_contiguous_user_shift_blocks(
        blocks_by_start=blocks_by_start,
        user_id=user_id,
        start_utc=tail_start,
        allowed_states=(RotationBlockState.UNCONFIRMED, RotationBlockState.CONFIRMED),
    )
    if not tail_run:
        return (), ()

    tail_head = tail_run[0]
    confirmed_starts = tuple(
        ensure_utc_datetime(block.block_start_utc) for block in tail_run if block.state is RotationBlockState.CONFIRMED
    )
    auto_start = compute_auto_schedule_start_utc(now_utc=now)

    # Returning tails starting inside the 15-minute imminent window with a CONFIRMED head stay
    # CONFIRMED because their pre-start check-in window has already passed.
    if tail_head.state is RotationBlockState.CONFIRMED and tail_start < auto_start:
        return (), (
            SchedulerWakeEffect(
                wake_kind=RotationWakeKind.PLAYTIME_BOUNDARY,
                wake_at_utc=tail_start,
                rotation_id=locked_rotation.id,
            ),
        )

    # Otherwise emit CHECKIN_DUE (even inside the imminent window when tail_head is already
    # UNCONFIRMED) and revert any contiguous CONFIRMED blocks in the run to UNCONFIRMED.
    updated: tuple[RotationBlockRecord, ...] = ()
    if confirmed_starts:
        updated = await uow.schedule.update_blocks_state(
            UpdateBlocksStateInput(
                rotation_id=locked_rotation.id,
                server_id=server_id,
                slot_id=slot_id,
                block_starts_utc=confirmed_starts,
                new_state=RotationBlockState.UNCONFIRMED,
                curr_time=now,
            )
        )
    return updated, (
        SchedulerWakeEffect(
            wake_kind=RotationWakeKind.CHECKIN_DUE,
            wake_at_utc=tail_start - _CHECKIN_LEAD_DELTA,
            rotation_id=locked_rotation.id,
        ),
    )
