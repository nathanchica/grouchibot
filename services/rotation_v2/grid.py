"""Pure UTC 30-minute scheduling window, availability projection, shift-run, and gap helpers."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Protocol
from uuid import UUID

from data.common.validators import ensure_utc_datetime
from data.rotation_v2.constants import RotationBlockSource, RotationBlockState, RotationFillStatus
from data.rotation_v2.grid import BLOCK_STEP, ceil_30m, floor_30m, require_30m_grid
from data.rotation_v2.types import (
    RotationBlockRecord,
    RotationFillRequestRecord,
    RotationOptOutRecord,
    RotationSlotRecord,
    RotationTeamRecord,
)
from services.availability.types import UtcAvailabilityInterval
from services.rotation_v2.constants import (
    IMMINENT_CUTOFF_MINUTES,
    MAX_SHIFT_SPAN,
    MIN_FILL_PING_REMAINING_MINUTES,
    SCHEDULE_HORIZON_HOURS,
    SCHEDULE_HORIZON_MIN_HOURS,
)
from services.rotation_v2.sticky import ClaimableGapDescriptor
from services.rotation_v2.types import RotationShiftRun

_IMMINENT_CUTOFF_DELTA: Final[timedelta] = timedelta(minutes=IMMINENT_CUTOFF_MINUTES)
_MIN_FILL_PING_REMAINING_DELTA: Final[timedelta] = timedelta(minutes=MIN_FILL_PING_REMAINING_MINUTES)
_HORIZON_TARGET_DELTA: Final[timedelta] = timedelta(hours=SCHEDULE_HORIZON_HOURS)
_HORIZON_MIN_DELTA: Final[timedelta] = timedelta(hours=SCHEDULE_HORIZON_MIN_HOURS)


class StintBlockEntryProtocol(Protocol):
    """Minimal block fields needed to measure contiguous shift stints."""

    @property
    def user_id(self) -> int: ...

    @property
    def starts_new_stint(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class BlockGapSpan:
    """Contiguous range of open 30-minute UTC blocks `[start_utc, end_utc)`."""

    start_utc: datetime
    end_utc: datetime

    def __post_init__(self) -> None:
        """Normalizes both endpoints to the UTC 30-minute grid and enforces positive length."""
        start_utc = require_30m_grid(value=self.start_utc, field_name="start_utc")
        end_utc = require_30m_grid(value=self.end_utc, field_name="end_utc")
        if end_utc <= start_utc:
            raise ValueError("end_utc must be after start_utc")
        object.__setattr__(self, "start_utc", start_utc)
        object.__setattr__(self, "end_utc", end_utc)

    @property
    def block_count(self) -> int:
        """Returns the number of 30-minute blocks inside this gap."""
        return (self.end_utc - self.start_utc) // BLOCK_STEP


def _coalesce_utc_intervals(
    *,
    intervals: Sequence[UtcAvailabilityInterval],
) -> tuple[tuple[datetime, datetime], ...]:
    """Merges overlapping or touching UTC intervals so split adjacent spans stay continuous."""
    if not intervals:
        return ()

    # Normalize once per interval so we do not convert endpoints multiple times.
    sorted_spans = sorted(
        (start_utc, end_utc)
        for item in intervals
        if (end_utc := ensure_utc_datetime(item.end_utc)) > (start_utc := ensure_utc_datetime(item.start_utc))
    )
    if not sorted_spans:
        return ()

    merged: list[tuple[datetime, datetime]] = []
    curr_start, curr_end = sorted_spans[0]
    for next_start, next_end in sorted_spans[1:]:
        # Touching intervals (next_start == curr_end) count as continuous coverage across a 30m block.
        if next_start <= curr_end:
            if next_end > curr_end:
                curr_end = next_end
        else:
            merged.append((curr_start, curr_end))
            curr_start, curr_end = next_start, next_end
    merged.append((curr_start, curr_end))
    return tuple(merged)


def _find_matching_fill_request_id(
    *,
    slot_fills: Sequence[RotationFillRequestRecord],
    gap_start_utc: datetime,
    gap_end_utc: datetime,
    holder_user_id: int | None,
) -> UUID | None:
    """Returns the earliest active fill request ID overlapping `[gap_start_utc, gap_end_utc)`."""
    for fill in slot_fills:
        if fill.holder_user_id != holder_user_id:
            continue
        fill_start = ensure_utc_datetime(fill.gap_start_utc)
        fill_end = ensure_utc_datetime(fill.gap_end_utc)
        # Match any overlap so a merged open span still surfaces an active fill starting after its first tick.
        if fill_start < gap_end_utc and fill_end > gap_start_utc:
            return fill.id
    return None


def index_opt_out_blocks_by_user(
    *,
    opt_outs: Sequence[RotationOptOutRecord],
) -> dict[int, frozenset[datetime]]:
    """Groups discrete opt-out timestamps by user ID after enforcing UTC 30-minute alignment."""
    grouped: dict[int, set[datetime]] = {}
    for opt_out in opt_outs:
        grouped.setdefault(opt_out.user_id, set()).add(
            require_30m_grid(value=opt_out.block_start_utc, field_name="opt_out.block_start_utc")
        )
    return {uid: frozenset(blocks) for uid, blocks in grouped.items()}


def order_slots_with_teams(
    *,
    teams: Sequence[RotationTeamRecord],
    slots: Sequence[RotationSlotRecord],
) -> tuple[tuple[RotationTeamRecord, RotationSlotRecord], ...]:
    """Pairs each slot with its team, rejecting duplicates or missing teams, in deterministic order."""
    teams_by_id: dict[UUID, RotationTeamRecord] = {}
    for team in teams:
        if team.id in teams_by_id:
            raise ValueError(f"Duplicate team id '{team.id}'")
        teams_by_id[team.id] = team

    seen_slot_ids: set[UUID] = set()
    ordered_slots: list[tuple[RotationTeamRecord, RotationSlotRecord]] = []
    for slot in slots:
        if slot.id in seen_slot_ids:
            raise ValueError(f"Duplicate slot id '{slot.id}'")
        seen_slot_ids.add(slot.id)
        team = teams_by_id.get(slot.team_id)
        if team is None:
            raise ValueError(f"Slot '{slot.id}' references unknown team '{slot.team_id}'")
        ordered_slots.append((team, slot))

    ordered_slots.sort(key=lambda item: (item[0].sort_order, item[0].id, item[1].sort_order, item[1].id))
    return tuple(ordered_slots)


def resolve_utc_now(*, curr_time: datetime | None = None) -> datetime:
    """Returns `curr_time` normalized to UTC, or the current UTC timestamp when omitted."""
    return datetime.now(UTC) if curr_time is None else ensure_utc_datetime(curr_time)


def compute_auto_schedule_start_utc(*, now_utc: datetime) -> datetime:
    """Returns the first UTC 30-minute block starting strictly more than 15 minutes after `now_utc`."""
    # Example: 06:12 -> cutoff 06:27 -> 06:30; exact 06:15 -> cutoff 06:30 -> 07:00.
    cutoff = ensure_utc_datetime(now_utc) + _IMMINENT_CUTOFF_DELTA
    return floor_30m(ts=cutoff) + BLOCK_STEP


def compute_target_horizon_end_utc(*, now_utc: datetime) -> datetime:
    """Returns the target rolling horizon end 24 hours (48 blocks) after the current block start."""
    return floor_30m(ts=ensure_utc_datetime(now_utc)) + _HORIZON_TARGET_DELTA


def compute_lookback_start_utc(*, now_utc: datetime) -> datetime:
    """Returns the 18-hour lookback start used to measure continuous stints crossing `now_utc`."""
    return floor_30m(ts=ensure_utc_datetime(now_utc)) - MAX_SHIFT_SPAN


def is_block_imminent_or_active(*, block_start_utc: datetime, now_utc: datetime) -> bool:
    """Returns True when a 30-minute block is active or starts within the 15-minute claim window."""
    block_start = require_30m_grid(value=block_start_utc, field_name="block_start_utc")
    now = ensure_utc_datetime(now_utc)
    return floor_30m(ts=now) <= block_start < compute_auto_schedule_start_utc(now_utc=now)


def is_block_auto_schedulable(*, block_start_utc: datetime, now_utc: datetime) -> bool:
    """Returns True when a 30-minute block starts strictly more than 15 minutes from `now_utc`."""
    block_start = require_30m_grid(value=block_start_utc, field_name="block_start_utc")
    return block_start >= compute_auto_schedule_start_utc(now_utc=now_utc)


def is_horizon_replenish_due(*, horizon_end_utc: datetime | None, now_utc: datetime) -> bool:
    """Returns True when the populated horizon is missing or has 18 hours or less remaining."""
    now = ensure_utc_datetime(now_utc)
    if horizon_end_utc is None:
        return True
    return ensure_utc_datetime(horizon_end_utc) - now <= _HORIZON_MIN_DELTA


def iter_30m_blocks(*, start_utc: datetime, end_utc: datetime) -> tuple[datetime, ...]:
    """Returns chronological 30-minute grid start timestamps inside `[start_utc, end_utc)`."""
    start = require_30m_grid(value=start_utc, field_name="start_utc")
    end = require_30m_grid(value=end_utc, field_name="end_utc")
    if end < start:
        raise ValueError("end_utc must be on or after start_utc")
    if start == end:
        return ()

    blocks: list[datetime] = []
    cursor = start
    while cursor < end:
        blocks.append(cursor)
        cursor += BLOCK_STEP
    return tuple(blocks)


def project_full_30m_blocks(
    *,
    intervals: Sequence[UtcAvailabilityInterval],
    start_utc: datetime,
    end_utc: datetime,
) -> frozenset[datetime]:
    """Projects UTC availability intervals into grid blocks fully covered for all 30 minutes."""
    start = require_30m_grid(value=start_utc, field_name="start_utc")
    end = require_30m_grid(value=end_utc, field_name="end_utc")
    if end < start:
        raise ValueError("end_utc must be on or after start_utc")
    if start == end or not intervals:
        return frozenset()

    # Merge adjacent spans first so e.g. [6:00, 6:15) + [6:15, 6:30) still qualifies for the 6:00 block.
    covered: set[datetime] = set()
    for span_start, span_end in _coalesce_utc_intervals(intervals=intervals):
        clipped_start = max(span_start, start)
        clipped_end = min(span_end, end)
        if clipped_end <= clipped_start:
            continue
        cursor = ceil_30m(ts=clipped_start)
        while cursor + BLOCK_STEP <= clipped_end:
            covered.add(cursor)
            cursor += BLOCK_STEP
    return frozenset(covered)


def resolve_fill_ping_target_block(
    *,
    gap_start_utc: datetime,
    gap_end_utc: datetime,
    now_utc: datetime,
) -> datetime | None:
    """Chooses which 30-minute block's availability filters fill pings, or `None` if under 15m left."""
    gap_start = require_30m_grid(value=gap_start_utc, field_name="gap_start_utc")
    gap_end = require_30m_grid(value=gap_end_utc, field_name="gap_end_utc")
    if gap_end <= gap_start:
        raise ValueError("gap_end_utc must be after gap_start_utc")

    now = ensure_utc_datetime(now_utc)
    effective_start = max(gap_start, now)
    # Skip batch pings when less than 15 minutes remain in the entire opening.
    if gap_end - effective_start < _MIN_FILL_PING_REMAINING_DELTA:
        return None
    if gap_start > now:
        return gap_start

    current_block = floor_30m(ts=now)
    current_block_end = current_block + BLOCK_STEP
    if current_block_end - now >= _MIN_FILL_PING_REMAINING_DELTA:
        return current_block
    # Less than 15 minutes remain in the current block, so filter candidates by the next block instead.
    return current_block_end


def derive_shift_runs(
    *,
    blocks: Sequence[RotationBlockRecord],
    split_on_new_stint: bool = True,
) -> tuple[RotationShiftRun, ...]:
    """Merges contiguous same-slot, same-user, same-state 30-minute blocks into `RotationShiftRun`s."""
    if not blocks:
        return ()

    # Normalize and verify each (slot_id, block_start_utc) appears only once.
    seen_keys: set[tuple[UUID, datetime]] = set()
    normalized: list[tuple[datetime, RotationBlockRecord]] = []
    for block in blocks:
        block_start = require_30m_grid(value=block.block_start_utc, field_name="block_start_utc")
        key = (block.slot_id, block_start)
        if key in seen_keys:
            raise ValueError(f"Duplicate block for slot '{block.slot_id}' at {block_start.isoformat()}")
        seen_keys.add(key)
        normalized.append((block_start, block))

    normalized.sort(key=lambda item: (item[1].slot_id, item[0]))

    runs: list[RotationShiftRun] = []
    first_start, first_block = normalized[0]
    curr_rotation_id = first_block.rotation_id
    curr_slot_id = first_block.slot_id
    curr_user_id = first_block.user_id
    curr_state = first_block.state
    curr_start = first_start
    curr_end = first_start + BLOCK_STEP
    curr_sources: list[RotationBlockSource] = [first_block.source]

    for block_start, block in normalized[1:]:
        can_extend = (
            block.rotation_id == curr_rotation_id
            and block.slot_id == curr_slot_id
            and block.user_id == curr_user_id
            and block.state is curr_state
            and block_start == curr_end
            and not (split_on_new_stint and block.starts_new_stint)
        )
        if can_extend:
            curr_end += BLOCK_STEP
            curr_sources.append(block.source)
            continue

        runs.append(
            RotationShiftRun(
                rotation_id=curr_rotation_id,
                slot_id=curr_slot_id,
                user_id=curr_user_id,
                start_utc=curr_start,
                end_utc=curr_end,
                state=curr_state,
                sources=tuple(dict.fromkeys(curr_sources)),
            )
        )
        curr_rotation_id = block.rotation_id
        curr_slot_id = block.slot_id
        curr_user_id = block.user_id
        curr_state = block.state
        curr_start = block_start
        curr_end = block_start + BLOCK_STEP
        curr_sources = [block.source]

    runs.append(
        RotationShiftRun(
            rotation_id=curr_rotation_id,
            slot_id=curr_slot_id,
            user_id=curr_user_id,
            start_utc=curr_start,
            end_utc=curr_end,
            state=curr_state,
            sources=tuple(dict.fromkeys(curr_sources)),
        )
    )
    runs.sort(key=lambda run: (run.start_utc, run.slot_id, run.end_utc))
    return tuple(runs)


def count_preceding_stint_blocks(
    *,
    slot_blocks_by_start: Mapping[datetime, StintBlockEntryProtocol],
    user_id: int,
    before_block_utc: datetime,
) -> int:
    """Counts consecutive blocks held by `user_id` immediately before `before_block_utc` in the same stint."""
    cursor = require_30m_grid(value=before_block_utc, field_name="before_block_utc") - BLOCK_STEP
    count = 0
    while (block := slot_blocks_by_start.get(cursor)) is not None and block.user_id == user_id:
        count += 1
        # A block flagged as starting a new stint is included, then stops walking further back.
        if block.starts_new_stint:
            break
        cursor -= BLOCK_STEP
    return count


def count_following_stint_blocks(
    *,
    slot_blocks_by_start: Mapping[datetime, StintBlockEntryProtocol],
    user_id: int,
    after_block_utc: datetime,
) -> int:
    """Counts consecutive blocks held by `user_id` immediately after `after_block_utc` in the same stint."""
    cursor = require_30m_grid(value=after_block_utc, field_name="after_block_utc") + BLOCK_STEP
    count = 0
    while (block := slot_blocks_by_start.get(cursor)) is not None and block.user_id == user_id:
        # Stop before counting a future block that explicitly starts a fresh stint.
        if block.starts_new_stint:
            break
        count += 1
        cursor += BLOCK_STEP
    return count


def compute_open_block_gaps(
    *,
    start_utc: datetime,
    end_utc: datetime,
    occupied_block_starts: Collection[datetime],
) -> tuple[BlockGapSpan, ...]:
    """Merges unoccupied 30-minute ticks inside `[start_utc, end_utc)` into contiguous gap spans."""
    start = require_30m_grid(value=start_utc, field_name="start_utc")
    end = require_30m_grid(value=end_utc, field_name="end_utc")
    if end < start:
        raise ValueError("end_utc must be on or after start_utc")
    if start == end:
        return ()

    occupied = {require_30m_grid(value=ts, field_name="occupied_block_starts") for ts in occupied_block_starts}
    gaps: list[BlockGapSpan] = []
    gap_start: datetime | None = None

    for tick in iter_30m_blocks(start_utc=start, end_utc=end):
        if tick in occupied:
            if gap_start is not None:
                gaps.append(BlockGapSpan(start_utc=gap_start, end_utc=tick))
                gap_start = None
        elif gap_start is None:
            gap_start = tick

    if gap_start is not None:
        gaps.append(BlockGapSpan(start_utc=gap_start, end_utc=end))
    return tuple(gaps)


def build_claimable_gaps(
    *,
    teams: Sequence[RotationTeamRecord],
    slots: Sequence[RotationSlotRecord],
    blocks: Sequence[RotationBlockRecord],
    active_fill_requests: Sequence[RotationFillRequestRecord],
    horizon_end_utc: datetime,
    now_utc: datetime,
) -> tuple[ClaimableGapDescriptor, ...]:
    """Builds ordered active/imminent OPEN and Needs Cover gap descriptors for the sticky claim board."""
    now = ensure_utc_datetime(now_utc)
    horizon_end = require_30m_grid(value=horizon_end_utc, field_name="horizon_end_utc")
    current_block = floor_30m(ts=now)
    auto_start = compute_auto_schedule_start_utc(now_utc=now)
    scan_end = min(auto_start, horizon_end)
    if scan_end <= current_block or not slots:
        return ()

    # Phase 1: Order teams/slots (rejecting duplicates or missing teams) and index blocks/fills.
    ordered_slots = order_slots_with_teams(teams=teams, slots=slots)

    blocks_by_slot: dict[UUID, dict[datetime, RotationBlockRecord]] = {}
    for block in blocks:
        block_start = require_30m_grid(value=block.block_start_utc, field_name="block_start_utc")
        slot_map = blocks_by_slot.setdefault(block.slot_id, {})
        if block_start in slot_map:
            raise ValueError(f"Duplicate block for slot '{block.slot_id}' at {block_start.isoformat()}")
        slot_map[block_start] = block

    fills_by_slot: dict[UUID, list[RotationFillRequestRecord]] = {}
    for fill in active_fill_requests:
        if fill.status is RotationFillStatus.ACTIVE:
            fills_by_slot.setdefault(fill.slot_id, []).append(fill)
    for slot_fills in fills_by_slot.values():
        slot_fills.sort(key=lambda fill: (ensure_utc_datetime(fill.gap_start_utc), fill.id))

    # Phase 2: Scan each slot across the active/imminent window and extend matching contiguous spans.
    descriptors: list[tuple[tuple[datetime, int, UUID, int, UUID], ClaimableGapDescriptor]] = []
    for team, slot in ordered_slots:
        slot_map = blocks_by_slot.get(slot.id, {})
        slot_fills = fills_by_slot.get(slot.id, ())
        cursor = current_block
        while cursor < scan_end:
            block = slot_map.get(cursor)
            if block is not None and block.state is RotationBlockState.NEEDS_COVER:
                span_end = cursor + BLOCK_STEP
                while span_end < horizon_end:
                    next_block = slot_map.get(span_end)
                    if (
                        next_block is None
                        or next_block.state is not RotationBlockState.NEEDS_COVER
                        or next_block.user_id != block.user_id
                    ):
                        break
                    span_end += BLOCK_STEP
                fill_id = _find_matching_fill_request_id(
                    slot_fills=slot_fills,
                    gap_start_utc=cursor,
                    gap_end_utc=span_end,
                    holder_user_id=block.user_id,
                )
                descriptors.append(
                    (
                        (cursor, team.sort_order, team.id, slot.sort_order, slot.id),
                        ClaimableGapDescriptor(
                            slot_id=slot.id,
                            team_name=team.name,
                            slot_name=slot.name,
                            gap_start_utc=cursor,
                            gap_end_utc=span_end,
                            is_needs_cover=True,
                            fill_request_id=fill_id,
                        ),
                    )
                )
                cursor = span_end
                continue

            if block is None:
                span_end = cursor + BLOCK_STEP
                while span_end < horizon_end and span_end not in slot_map:
                    span_end += BLOCK_STEP
                fill_id = _find_matching_fill_request_id(
                    slot_fills=slot_fills,
                    gap_start_utc=cursor,
                    gap_end_utc=span_end,
                    holder_user_id=None,
                )
                descriptors.append(
                    (
                        (cursor, team.sort_order, team.id, slot.sort_order, slot.id),
                        ClaimableGapDescriptor(
                            slot_id=slot.id,
                            team_name=team.name,
                            slot_name=slot.name,
                            gap_start_utc=cursor,
                            gap_end_utc=span_end,
                            is_needs_cover=False,
                            fill_request_id=fill_id,
                        ),
                    )
                )
                cursor = span_end
                continue

            cursor += BLOCK_STEP

    descriptors.sort(key=lambda item: item[0])
    return tuple(descriptor for _, descriptor in descriptors)
