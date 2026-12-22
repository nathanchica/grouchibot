"""Pure deterministic 30-minute rotation v2 auto-scheduler and cover candidate ranker."""

from collections import deque
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from uuid import UUID

from data.common.validators import ensure_utc_datetime, validate_positive_snowflake
from data.rotation_v2.constants import (
    BLOCK_DURATION_SECONDS,
    RotationBlockSource,
    RotationBlockState,
)
from data.rotation_v2.grid import BLOCK_STEP, floor_30m, require_30m_grid
from data.rotation_v2.types import RotationBlockRecord, RotationSlotRecord, RotationTeamRecord
from data.rotation_v2.validators import RotationBlockWrite
from services.rotation_v2.constants import FILL_PING_BATCH_SIZE, MAX_SHIFT_BLOCKS
from services.rotation_v2.grid import (
    compute_auto_schedule_start_utc,
    count_following_stint_blocks,
    count_preceding_stint_blocks,
    iter_30m_blocks,
    order_slots_with_teams,
)
from utils.validation import is_strict_int

type CandidateRankKey = tuple[int, int, int, int, datetime, int, int]
type SlotRank = tuple[int, UUID, int, UUID]


def _validate_strict_int(*, value: int, field_name: str, min_value: int | None = None) -> int:
    """Rejects booleans (subtypes of int) and enforces an optional inclusive lower bound."""
    if not is_strict_int(value):
        raise ValueError(f"{field_name} must be an integer, not bool")
    if min_value is not None and value < min_value:
        raise ValueError(f"{field_name} must be at least {min_value}")
    return value


def _empty_playtime_map() -> Mapping[int, int]:
    return {}


def _freeze_playtime_map(*, raw_map: Mapping[int, int]) -> Mapping[int, int]:
    """Validates positive user IDs and non-negative seconds, returning a read-only copy."""
    frozen: dict[int, int] = {}
    for uid, seconds in raw_map.items():
        validate_positive_snowflake(value=uid, field_name="rolling_7d_playtime_seconds key")
        frozen[uid] = _validate_strict_int(
            value=seconds,
            field_name="rolling_7d_playtime_seconds value",
            min_value=0,
        )
    return MappingProxyType(frozen)


def _normalize_block_set(*, blocks: Collection[datetime], field_name: str) -> frozenset[datetime]:
    """Normalizes every timestamp in `blocks` to the UTC 30-minute grid."""
    return frozenset(require_30m_grid(value=ts, field_name=field_name) for ts in blocks)


@dataclass(frozen=True, slots=True)
class EngineSlotSpec:
    """Slot ordering metadata and priority roster pool passed into the scheduling solver."""

    slot_id: UUID
    team_id: UUID
    team_sort_order: int
    slot_sort_order: int
    priority_user_ids: frozenset[int] = frozenset()

    def __post_init__(self) -> None:
        """Validates non-boolean sort orders and positive snowflake priority IDs."""
        _validate_strict_int(value=self.team_sort_order, field_name="team_sort_order")
        _validate_strict_int(value=self.slot_sort_order, field_name="slot_sort_order")
        for uid in self.priority_user_ids:
            validate_positive_snowflake(value=uid, field_name="priority_user_id")
        object.__setattr__(self, "priority_user_ids", frozenset(self.priority_user_ids))

    @property
    def slot_rank(self) -> SlotRank:
        """Returns the deterministic tie-break tuple ordering teams and slots."""
        return (self.team_sort_order, self.team_id, self.slot_sort_order, self.slot_id)


@dataclass(frozen=True, slots=True)
class EngineCandidateSpec:
    """Eligible roster candidate with projected full 30-minute available and opt-out blocks."""

    user_id: int
    joined_at: datetime
    sort_order: int
    character_level: int | None = None
    available_blocks: frozenset[datetime] = frozenset()
    opt_out_blocks: frozenset[datetime] = frozenset()

    def __post_init__(self) -> None:
        """Validates snowflake/numeric fields and normalizes block sets to UTC 30-minute ticks."""
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        object.__setattr__(self, "joined_at", ensure_utc_datetime(self.joined_at))
        _validate_strict_int(value=self.sort_order, field_name="sort_order")
        if self.character_level is not None:
            _validate_strict_int(value=self.character_level, field_name="character_level", min_value=0)
        object.__setattr__(
            self,
            "available_blocks",
            _normalize_block_set(blocks=self.available_blocks, field_name="available_blocks"),
        )
        object.__setattr__(
            self,
            "opt_out_blocks",
            _normalize_block_set(blocks=self.opt_out_blocks, field_name="opt_out_blocks"),
        )

    @property
    def level_tier(self) -> int:
        """Returns `0` when a ClassicRank level is known, or `1` for unscanned characters."""
        return 0 if self.character_level is not None else 1


@dataclass(frozen=True, slots=True)
class ExternalBusyBlock:
    """Single 30-minute block where a player is booked in another running rotation in the server."""

    user_id: int
    block_start_utc: datetime

    def __post_init__(self) -> None:
        """Validates `user_id` and aligns `block_start_utc` to the UTC 30-minute grid."""
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        object.__setattr__(
            self,
            "block_start_utc",
            require_30m_grid(value=self.block_start_utc, field_name="block_start_utc"),
        )


@dataclass(frozen=True, slots=True)
class SchedulingRequest:
    """Immutable snapshot of all inputs required to fill open 30-minute blocks deterministically."""

    now_utc: datetime
    schedule_start_utc: datetime
    horizon_end_utc: datetime
    slots: tuple[EngineSlotSpec, ...] = ()
    candidates: tuple[EngineCandidateSpec, ...] = ()
    rotation_blocks: tuple[RotationBlockRecord, ...] = ()
    other_running_server_blocks: tuple[ExternalBusyBlock, ...] = ()
    rolling_7d_playtime_seconds: Mapping[int, int] = field(default_factory=_empty_playtime_map)

    def __post_init__(self) -> None:
        """Enforces UTC grid alignment, the 15-minute imminent cutoff, and unique slot/candidate IDs."""
        now_utc = ensure_utc_datetime(self.now_utc)
        schedule_start = require_30m_grid(value=self.schedule_start_utc, field_name="schedule_start_utc")
        horizon_end = require_30m_grid(value=self.horizon_end_utc, field_name="horizon_end_utc")

        # Never auto-schedule active or imminent blocks inside the 15-minute claim window.
        min_auto_start = compute_auto_schedule_start_utc(now_utc=now_utc)
        if schedule_start < min_auto_start:
            raise ValueError(
                f"schedule_start_utc ({schedule_start.isoformat()}) must be on or after "
                f"the 15-minute cutoff ({min_auto_start.isoformat()})"
            )
        if horizon_end < schedule_start:
            raise ValueError("horizon_end_utc must be on or after schedule_start_utc")

        slot_ids = [slot.slot_id for slot in self.slots]
        if len(slot_ids) != len(set(slot_ids)):
            raise ValueError("slots must have unique slot_id values")

        candidate_ids = [candidate.user_id for candidate in self.candidates]
        if len(candidate_ids) != len(set(candidate_ids)):
            raise ValueError("candidates must have unique user_id values")

        object.__setattr__(self, "now_utc", now_utc)
        object.__setattr__(self, "schedule_start_utc", schedule_start)
        object.__setattr__(self, "horizon_end_utc", horizon_end)
        object.__setattr__(
            self,
            "rolling_7d_playtime_seconds",
            _freeze_playtime_map(raw_map=self.rolling_7d_playtime_seconds),
        )


@dataclass(frozen=True, slots=True)
class PlannedBlockAssignment:
    """Single new `auto` block assignment emitted by `compute_rotation_schedule`."""

    slot_id: UUID
    block_start_utc: datetime
    user_id: int
    source: RotationBlockSource = RotationBlockSource.AUTO
    state: RotationBlockState = RotationBlockState.UNCONFIRMED
    starts_new_stint: bool = False

    def __post_init__(self) -> None:
        """Validates `user_id` and aligns `block_start_utc` to the UTC 30-minute grid."""
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        object.__setattr__(
            self,
            "block_start_utc",
            require_30m_grid(value=self.block_start_utc, field_name="block_start_utc"),
        )

    def to_block_write(self) -> RotationBlockWrite:
        """Converts this planned assignment into a validated data-layer write payload."""
        return RotationBlockWrite(
            slot_id=self.slot_id,
            block_start_utc=self.block_start_utc,
            user_id=self.user_id,
            source=self.source,
            state=self.state,
            starts_new_stint=self.starts_new_stint,
        )


@dataclass(frozen=True, slots=True)
class SchedulingPlan:
    """Output of `compute_rotation_schedule`: new block assignments and still-open slot ticks."""

    assignments: tuple[PlannedBlockAssignment, ...]
    open_blocks: tuple[tuple[UUID, datetime], ...]

    @property
    def has_assignments(self) -> bool:
        """Returns True when at least one new block assignment was generated."""
        return bool(self.assignments)

    def to_block_writes(self) -> tuple[RotationBlockWrite, ...]:
        """Converts all planned assignments into data-layer `RotationBlockWrite` payloads."""
        return tuple(assignment.to_block_write() for assignment in self.assignments)


@dataclass(frozen=True, slots=True)
class FillRankingRequest:
    """Immutable snapshot of inputs for ranking cover/open-gap ping candidates."""

    now_utc: datetime
    target_block_utc: datetime
    slot: EngineSlotSpec
    candidates: tuple[EngineCandidateSpec, ...] = ()
    rotation_blocks: tuple[RotationBlockRecord, ...] = ()
    other_running_server_blocks: tuple[ExternalBusyBlock, ...] = ()
    rolling_7d_playtime_seconds: Mapping[int, int] = field(default_factory=_empty_playtime_map)
    holder_user_id: int | None = None
    excluded_user_ids: frozenset[int] = frozenset()

    def __post_init__(self) -> None:
        """Normalizes timestamps, rejects ended target blocks, validates IDs, and freezes playtime."""
        now_utc = ensure_utc_datetime(self.now_utc)
        target_block = require_30m_grid(value=self.target_block_utc, field_name="target_block_utc")
        if target_block + BLOCK_STEP <= now_utc:
            raise ValueError("target_block_utc must not have already ended")

        candidate_ids = [candidate.user_id for candidate in self.candidates]
        if len(candidate_ids) != len(set(candidate_ids)):
            raise ValueError("candidates must have unique user_id values")

        if self.holder_user_id is not None:
            validate_positive_snowflake(value=self.holder_user_id, field_name="holder_user_id")
        for uid in self.excluded_user_ids:
            validate_positive_snowflake(value=uid, field_name="excluded_user_id")

        object.__setattr__(self, "now_utc", now_utc)
        object.__setattr__(self, "target_block_utc", target_block)
        object.__setattr__(self, "excluded_user_ids", frozenset(self.excluded_user_ids))
        object.__setattr__(
            self,
            "rolling_7d_playtime_seconds",
            _freeze_playtime_map(raw_map=self.rolling_7d_playtime_seconds),
        )


@dataclass(frozen=True, slots=True)
class RankedFillCandidate:
    """Single eligible cover candidate ordered by priority pool then fairness ranking."""

    user_id: int
    is_priority: bool
    fairness_seconds: int
    character_level: int | None
    consecutive_available_blocks: int
    rank_key: CandidateRankKey


@dataclass(frozen=True, slots=True)
class FillPingBatch:
    """Next batch of ranked candidate user IDs to ping for an active fill request."""

    user_ids: tuple[int, ...]
    remaining_unpinged_count: int

    @property
    def has_more(self) -> bool:
        """Returns True when additional unpinged candidates remain after this batch."""
        return self.remaining_unpinged_count > 0


@dataclass(frozen=True, slots=True)
class _SlotBlockEntry:
    """Compact block state tracked inside the solver's slot timeline."""

    user_id: int
    source: RotationBlockSource
    state: RotationBlockState
    starts_new_stint: bool


def _empty_assignments() -> list[PlannedBlockAssignment]:
    return []


def _empty_open_blocks() -> list[tuple[UUID, datetime]]:
    return []


@dataclass(slots=True)
class _SolverState:
    """Mutable working maps updated block by block during `compute_rotation_schedule`."""

    ordered_slots: tuple[EngineSlotSpec, ...]
    candidate_by_id: dict[int, EngineCandidateSpec]
    slot_blocks_by_start: dict[UUID, dict[datetime, _SlotBlockEntry]]
    user_busy_blocks: dict[int, set[datetime]]
    fairness_seconds: dict[int, int]
    available_by_block: dict[datetime, tuple[EngineCandidateSpec, ...]]
    consecutive_blocks_by_user: dict[int, dict[datetime, int]]
    assignments: list[PlannedBlockAssignment] = field(default_factory=_empty_assignments)
    open_blocks: list[tuple[UUID, datetime]] = field(default_factory=_empty_open_blocks)


def _index_rotation_blocks(
    *,
    rotation_blocks: Sequence[RotationBlockRecord],
) -> tuple[dict[UUID, dict[datetime, _SlotBlockEntry]], dict[int, set[datetime]], dict[datetime, set[int]]]:
    """Indexes existing blocks by slot/tick, user/tick, and tick/users while rejecting conflicts."""
    slot_blocks_by_start: dict[UUID, dict[datetime, _SlotBlockEntry]] = {}
    user_busy_blocks: dict[int, set[datetime]] = {}
    users_by_block: dict[datetime, set[int]] = {}

    for block in rotation_blocks:
        block_start = require_30m_grid(value=block.block_start_utc, field_name="block_start_utc")
        slot_map = slot_blocks_by_start.setdefault(block.slot_id, {})
        if block_start in slot_map:
            raise ValueError(f"Duplicate rotation block for slot '{block.slot_id}' at {block_start.isoformat()}")
        user_busy = user_busy_blocks.setdefault(block.user_id, set())
        if block_start in user_busy:
            raise ValueError(f"Intra-rotation double booking for user '{block.user_id}' at {block_start.isoformat()}")
        slot_map[block_start] = _SlotBlockEntry(
            user_id=block.user_id,
            source=block.source,
            state=block.state,
            starts_new_stint=block.starts_new_stint,
        )
        user_busy.add(block_start)
        users_by_block.setdefault(block_start, set()).add(block.user_id)

    return slot_blocks_by_start, user_busy_blocks, users_by_block


def _add_external_busy_blocks(
    *,
    user_busy_blocks: dict[int, set[datetime]],
    other_running_server_blocks: Sequence[ExternalBusyBlock],
    min_block_utc: datetime,
) -> None:
    """Marks blocks held in other running rotations on the same server as unavailable."""
    for busy in other_running_server_blocks:
        if busy.block_start_utc >= min_block_utc:
            user_busy_blocks.setdefault(busy.user_id, set()).add(busy.block_start_utc)


def _compute_fairness_seconds_before(
    *,
    base_rolling_seconds: Mapping[int, int],
    rotation_blocks: Sequence[RotationBlockRecord],
    now_utc: datetime,
    target_block_utc: datetime,
) -> dict[int, int]:
    """Combines tracked 7-day seconds with remaining active current-block and upcoming scheduled time."""
    fairness = dict(base_rolling_seconds)
    current_block = floor_30m(ts=now_utc)

    for block in rotation_blocks:
        block_start = require_30m_grid(value=block.block_start_utc, field_name="block_start_utc")
        block_end = block_start + BLOCK_STEP
        if block_start >= target_block_utc or block_end <= now_utc:
            continue
        if block_start <= current_block:
            # Count only the unelapsed remainder of an active confirmed/cover block to avoid
            # double-counting seconds already summed into rolling_7d_playtime_seconds.
            if block.state is not RotationBlockState.UNCONFIRMED:
                remaining_seconds = int((block_end - now_utc).total_seconds())
                if remaining_seconds > 0:
                    fairness[block.user_id] = fairness.get(block.user_id, 0) + remaining_seconds
        else:
            fairness[block.user_id] = fairness.get(block.user_id, 0) + BLOCK_DURATION_SECONDS

    return fairness


def _count_consecutive_available_blocks(
    *,
    candidate: EngineCandidateSpec,
    start_block_utc: datetime,
    busy_blocks: Collection[datetime],
) -> int:
    """Counts consecutive available, non-opted-out, unbooked blocks from `start_block_utc` up to 36."""
    count = 0
    cursor = start_block_utc
    while count < MAX_SHIFT_BLOCKS:
        if cursor not in candidate.available_blocks:
            break
        if cursor in candidate.opt_out_blocks:
            break
        if cursor in busy_blocks:
            break
        count += 1
        cursor += BLOCK_STEP
    return count


def _precompute_candidate_availability(
    *,
    candidates: Sequence[EngineCandidateSpec],
    schedule_blocks: Sequence[datetime],
    user_busy_blocks: Mapping[int, set[datetime]],
) -> tuple[dict[datetime, tuple[EngineCandidateSpec, ...]], dict[int, dict[datetime, int]]]:
    """Indexes available non-opted-out candidates per tick and precomputes consecutive block streaks."""
    if not candidates or not schedule_blocks:
        return {}, {}

    first_block = schedule_blocks[0]
    horizon_end = schedule_blocks[-1] + BLOCK_STEP
    last_lookahead = schedule_blocks[-1] + (MAX_SHIFT_BLOCKS - 1) * BLOCK_STEP
    available_lists: dict[datetime, list[EngineCandidateSpec]] = {}
    consecutive_by_user: dict[int, dict[datetime, int]] = {}

    for candidate in candidates:
        if not candidate.available_blocks:
            continue
        max_avail = max(candidate.available_blocks)
        if max_avail < first_block:
            continue

        # Walk backward from the lookahead end so every in-horizon tick gets its streak in one pass.
        # Solver assignments only touch the current tick, so future streaks for unassigned users stay static.
        busy_blocks = user_busy_blocks.get(candidate.user_id, ())
        user_streaks: dict[datetime, int] = {}
        streak = 0
        cursor = min(last_lookahead, max_avail)
        while cursor >= first_block:
            if (
                cursor in candidate.available_blocks
                and cursor not in candidate.opt_out_blocks
                and cursor not in busy_blocks
            ):
                streak = min(streak + 1, MAX_SHIFT_BLOCKS)
                if cursor < horizon_end:
                    user_streaks[cursor] = streak
                    available_lists.setdefault(cursor, []).append(candidate)
            else:
                streak = 0
            cursor -= BLOCK_STEP

        if user_streaks:
            consecutive_by_user[candidate.user_id] = user_streaks

    return {tick: tuple(items) for tick, items in available_lists.items()}, consecutive_by_user


def _make_candidate_rank_key(
    *,
    candidate: EngineCandidateSpec,
    recent_seconds: int,
    consecutive_blocks: int,
) -> CandidateRankKey:
    """Builds the deterministic ranking tuple shared by auto-scheduling and fill ranking."""
    return (
        recent_seconds,
        candidate.level_tier,
        -(candidate.character_level or 0),
        -consecutive_blocks,
        candidate.joined_at,
        candidate.sort_order,
        candidate.user_id,
    )


def _build_candidate_rank_key(
    *,
    candidate: EngineCandidateSpec,
    fairness_seconds: Mapping[int, int],
    block_start_utc: datetime,
    user_busy_blocks: Mapping[int, set[datetime]],
) -> tuple[CandidateRankKey, int, int]:
    """Builds the deterministic ranking key: fairness, level, consecutive availability, join order."""
    recent_seconds = fairness_seconds.get(candidate.user_id, 0)
    consecutive_blocks = _count_consecutive_available_blocks(
        candidate=candidate,
        start_block_utc=block_start_utc,
        busy_blocks=user_busy_blocks.get(candidate.user_id, ()),
    )
    key = _make_candidate_rank_key(
        candidate=candidate,
        recent_seconds=recent_seconds,
        consecutive_blocks=consecutive_blocks,
    )
    return key, recent_seconds, consecutive_blocks


def _build_solver_rank_key(
    *,
    candidate: EngineCandidateSpec,
    block_start_utc: datetime,
    state: _SolverState,
) -> CandidateRankKey:
    """Builds a candidate's ranking key in O(1) using precomputed consecutive availability streaks."""
    recent_seconds = state.fairness_seconds.get(candidate.user_id, 0)
    consecutive_blocks = state.consecutive_blocks_by_user.get(candidate.user_id, {}).get(block_start_utc, 0)
    return _make_candidate_rank_key(
        candidate=candidate,
        recent_seconds=recent_seconds,
        consecutive_blocks=consecutive_blocks,
    )


def _passes_slot_stint_rules(
    *,
    slot_map: Mapping[datetime, _SlotBlockEntry],
    user_id: int,
    block_start_utc: datetime,
) -> bool:
    """Checks the no-claim-extension rule and bidirectional 18-hour stint cap for one slot."""
    prev_entry = slot_map.get(block_start_utc - BLOCK_STEP)
    has_prev = False
    if prev_entry is not None and prev_entry.user_id == user_id:
        # Claims lock only the explicitly claimed blocks, so auto-scheduling never tacks
        # additional blocks onto the end of any CLAIM block (even a starts_new_stint reset claim).
        if prev_entry.source is RotationBlockSource.CLAIM:
            return False
        has_prev = True

    next_entry = slot_map.get(block_start_utc + BLOCK_STEP)
    has_next = next_entry is not None and next_entry.user_id == user_id

    # Fast path: when neither neighbor on this slot belongs to the user, stint length is always 1.
    if not has_prev and not has_next:
        return True

    # Check both preceding and following contiguous blocks so filling a gap cannot bridge past 36 blocks.
    before_count = (
        count_preceding_stint_blocks(
            slot_blocks_by_start=slot_map,
            user_id=user_id,
            before_block_utc=block_start_utc,
        )
        if has_prev
        else 0
    )
    after_count = (
        count_following_stint_blocks(
            slot_blocks_by_start=slot_map,
            user_id=user_id,
            after_block_utc=block_start_utc,
        )
        if has_next
        else 0
    )
    return (before_count + 1 + after_count) <= MAX_SHIFT_BLOCKS


def _can_assign_to_slot(
    *,
    slot_id: UUID,
    candidate: EngineCandidateSpec,
    block_start_utc: datetime,
    state: _SolverState,
) -> bool:
    """Checks availability, opt-out, exclusivity, no-claim-extension, and bidirectional 18-hour cap."""
    if block_start_utc not in candidate.available_blocks:
        return False
    if block_start_utc in candidate.opt_out_blocks:
        return False
    if block_start_utc in state.user_busy_blocks.get(candidate.user_id, ()):
        return False

    slot_map = state.slot_blocks_by_start.get(slot_id, {})
    return _passes_slot_stint_rules(
        slot_map=slot_map,
        user_id=candidate.user_id,
        block_start_utc=block_start_utc,
    )


def _record_assignment(
    *,
    slot_id: UUID,
    user_id: int,
    block_start_utc: datetime,
    state: _SolverState,
    open_slots: dict[UUID, EngineSlotSpec],
    rotation_users_in_block: set[int],
) -> None:
    """Records a newly assigned `auto` block across solver timelines and removes the slot from open."""
    state.slot_blocks_by_start.setdefault(slot_id, {})[block_start_utc] = _SlotBlockEntry(
        user_id=user_id,
        source=RotationBlockSource.AUTO,
        state=RotationBlockState.UNCONFIRMED,
        starts_new_stint=False,
    )
    state.user_busy_blocks.setdefault(user_id, set()).add(block_start_utc)
    state.assignments.append(
        PlannedBlockAssignment(
            slot_id=slot_id,
            block_start_utc=block_start_utc,
            user_id=user_id,
            source=RotationBlockSource.AUTO,
            state=RotationBlockState.UNCONFIRMED,
            starts_new_stint=False,
        )
    )
    open_slots.pop(slot_id, None)
    rotation_users_in_block.add(user_id)


def _assign_continuing_holders(
    *,
    block_start_utc: datetime,
    state: _SolverState,
    open_slots: dict[UUID, EngineSlotSpec],
    rotation_users_in_block: set[int],
    priority_only: bool,
) -> None:
    """Extends eligible holders from `block_start_utc - 30m` for the requested pool (priority or general)."""
    for slot in tuple(open_slots.values()):
        prev_entry = state.slot_blocks_by_start.get(slot.slot_id, {}).get(block_start_utc - BLOCK_STEP)
        if prev_entry is None:
            continue
        # Do not carry forward a holder who is actively seeking cover or finished a CLAIM-only window.
        if prev_entry.state is RotationBlockState.NEEDS_COVER or prev_entry.source is RotationBlockSource.CLAIM:
            continue
        is_priority_holder = prev_entry.user_id in slot.priority_user_ids
        if priority_only and not is_priority_holder:
            continue
        if not priority_only and is_priority_holder:
            continue

        candidate = state.candidate_by_id.get(prev_entry.user_id)
        if candidate is None:
            continue
        if not _can_assign_to_slot(
            slot_id=slot.slot_id,
            candidate=candidate,
            block_start_utc=block_start_utc,
            state=state,
        ):
            continue

        _record_assignment(
            slot_id=slot.slot_id,
            user_id=candidate.user_id,
            block_start_utc=block_start_utc,
            state=state,
            open_slots=open_slots,
            rotation_users_in_block=rotation_users_in_block,
        )


def _assign_global_priority_pool(
    *,
    block_start_utc: datetime,
    state: _SolverState,
    open_slots: dict[UUID, EngineSlotSpec],
    rotation_users_in_block: set[int],
    rank_key_cache: dict[int, CandidateRankKey],
) -> None:
    """Collects and globally sorts all valid `(priority candidate, open slot)` pairs before assigning."""
    priority_pairs: list[tuple[CandidateRankKey, SlotRank, EngineCandidateSpec, EngineSlotSpec]] = []

    for slot in open_slots.values():
        if not slot.priority_user_ids:
            continue
        for uid in slot.priority_user_ids:
            candidate = state.candidate_by_id.get(uid)
            if candidate is None:
                continue
            if not _can_assign_to_slot(
                slot_id=slot.slot_id,
                candidate=candidate,
                block_start_utc=block_start_utc,
                state=state,
            ):
                continue
            rank_key = rank_key_cache.get(uid)
            if rank_key is None:
                rank_key = _build_solver_rank_key(
                    candidate=candidate,
                    block_start_utc=block_start_utc,
                    state=state,
                )
                rank_key_cache[uid] = rank_key
            priority_pairs.append((rank_key, slot.slot_rank, candidate, slot))

    priority_pairs.sort(key=lambda item: (item[0], item[1]))
    for _, _, candidate, slot in priority_pairs:
        if slot.slot_id not in open_slots:
            continue
        if block_start_utc in state.user_busy_blocks.get(candidate.user_id, ()):
            continue
        _record_assignment(
            slot_id=slot.slot_id,
            user_id=candidate.user_id,
            block_start_utc=block_start_utc,
            state=state,
            open_slots=open_slots,
            rotation_users_in_block=rotation_users_in_block,
        )


def _assign_general_pool(
    *,
    block_start_utc: datetime,
    state: _SolverState,
    open_slots: dict[UUID, EngineSlotSpec],
    rotation_users_in_block: set[int],
    rank_key_cache: dict[int, CandidateRankKey],
) -> None:
    """Fills any remaining open slots in deterministic slot order using the best eligible candidate."""
    ranked_candidates: list[tuple[CandidateRankKey, EngineCandidateSpec]] = []
    for candidate in state.available_by_block.get(block_start_utc, ()):
        if block_start_utc in state.user_busy_blocks.get(candidate.user_id, ()):
            continue
        rank_key = rank_key_cache.get(candidate.user_id)
        if rank_key is None:
            rank_key = _build_solver_rank_key(
                candidate=candidate,
                block_start_utc=block_start_utc,
                state=state,
            )
            rank_key_cache[candidate.user_id] = rank_key
        ranked_candidates.append((rank_key, candidate))

    if not ranked_candidates:
        return

    # Rank keys depend only on (candidate, block_start_utc) and are strictly unique via user_id.
    # Sorting once into a queue avoids rescanning the roster for every slot: each slot can only
    # reject at most 2 neighbors (prev_user and next_user) on stint/claim rules, so it checks at most 3.
    ranked_candidates.sort(key=lambda item: item[0])
    queue = deque(candidate for _, candidate in ranked_candidates)

    for slot in tuple(open_slots.values()):
        if not queue:
            break
        slot_map = state.slot_blocks_by_start.get(slot.slot_id, {})
        deferred: list[EngineCandidateSpec] = []
        chosen: EngineCandidateSpec | None = None
        while queue:
            candidate = queue.popleft()
            if _passes_slot_stint_rules(
                slot_map=slot_map,
                user_id=candidate.user_id,
                block_start_utc=block_start_utc,
            ):
                chosen = candidate
                break
            deferred.append(candidate)

        if deferred:
            queue.extendleft(reversed(deferred))
        if chosen is not None:
            _record_assignment(
                slot_id=slot.slot_id,
                user_id=chosen.user_id,
                block_start_utc=block_start_utc,
                state=state,
                open_slots=open_slots,
                rotation_users_in_block=rotation_users_in_block,
            )


def engine_slots_from_snapshot(
    *,
    teams: Sequence[RotationTeamRecord],
    slots: Sequence[RotationSlotRecord],
) -> tuple[EngineSlotSpec, ...]:
    """Converts persisted team and slot DTOs into deterministically ordered `EngineSlotSpec` values."""
    ordered = order_slots_with_teams(teams=teams, slots=slots)
    return tuple(
        EngineSlotSpec(
            slot_id=slot.id,
            team_id=team.id,
            team_sort_order=team.sort_order,
            slot_sort_order=slot.sort_order,
            priority_user_ids=frozenset(slot.priority_user_ids),
        )
        for team, slot in ordered
    )


def external_busy_blocks_from_records(
    *,
    blocks: Sequence[RotationBlockRecord],
) -> tuple[ExternalBusyBlock, ...]:
    """Converts cross-rotation block DTOs into server-wide `ExternalBusyBlock` exclusions."""
    return tuple(
        ExternalBusyBlock(
            user_id=block.user_id,
            block_start_utc=block.block_start_utc,
        )
        for block in blocks
    )


def compute_rotation_schedule(*, request: SchedulingRequest) -> SchedulingPlan:
    """Fills open 30-minute blocks in `[schedule_start_utc, horizon_end_utc)` without bumping existing rows."""
    ordered_slots = tuple(sorted(request.slots, key=lambda slot: slot.slot_rank))
    slot_rank_by_id = {slot.slot_id: slot.slot_rank for slot in ordered_slots}
    slot_blocks_by_start, user_busy_blocks, existing_users_by_block = _index_rotation_blocks(
        rotation_blocks=request.rotation_blocks
    )
    _add_external_busy_blocks(
        user_busy_blocks=user_busy_blocks,
        other_running_server_blocks=request.other_running_server_blocks,
        min_block_utc=request.schedule_start_utc,
    )
    schedule_blocks = iter_30m_blocks(start_utc=request.schedule_start_utc, end_utc=request.horizon_end_utc)
    available_by_block, consecutive_blocks_by_user = _precompute_candidate_availability(
        candidates=request.candidates,
        schedule_blocks=schedule_blocks,
        user_busy_blocks=user_busy_blocks,
    )
    # Seed fairness with tracked 7-day seconds plus remaining active and already-scheduled blocks before start.
    fairness_seconds = _compute_fairness_seconds_before(
        base_rolling_seconds=request.rolling_7d_playtime_seconds,
        rotation_blocks=request.rotation_blocks,
        now_utc=request.now_utc,
        target_block_utc=request.schedule_start_utc,
    )

    state = _SolverState(
        ordered_slots=ordered_slots,
        candidate_by_id={candidate.user_id: candidate for candidate in request.candidates},
        slot_blocks_by_start=slot_blocks_by_start,
        user_busy_blocks=user_busy_blocks,
        fairness_seconds=fairness_seconds,
        available_by_block=available_by_block,
        consecutive_blocks_by_user=consecutive_blocks_by_user,
    )

    for block_start in schedule_blocks:
        rotation_users_in_block = set(existing_users_by_block.get(block_start, ()))
        open_slots = {
            slot.slot_id: slot
            for slot in state.ordered_slots
            if block_start not in state.slot_blocks_by_start.get(slot.slot_id, {})
        }

        if open_slots and state.candidate_by_id:
            rank_key_cache: dict[int, CandidateRankKey] = {}
            # Sub-pass 1A: Continuing priority holders stay seamlessly on their priority slot.
            _assign_continuing_holders(
                block_start_utc=block_start,
                state=state,
                open_slots=open_slots,
                rotation_users_in_block=rotation_users_in_block,
                priority_only=True,
            )
            # Sub-pass 1B: Evaluate all remaining priority pools globally before any general slot picks.
            if open_slots:
                _assign_global_priority_pool(
                    block_start_utc=block_start,
                    state=state,
                    open_slots=open_slots,
                    rotation_users_in_block=rotation_users_in_block,
                    rank_key_cache=rank_key_cache,
                )
            # Sub-pass 2A: Continuing general-roster holders stay on their slot when no priority player fits.
            if open_slots:
                _assign_continuing_holders(
                    block_start_utc=block_start,
                    state=state,
                    open_slots=open_slots,
                    rotation_users_in_block=rotation_users_in_block,
                    priority_only=False,
                )
            # Sub-pass 2B: Assign the best remaining eligible general candidate (no solo 18h override pass).
            if open_slots:
                _assign_general_pool(
                    block_start_utc=block_start,
                    state=state,
                    open_slots=open_slots,
                    rotation_users_in_block=rotation_users_in_block,
                    rank_key_cache=rank_key_cache,
                )

        # Record any slots that stayed open at this tick.
        for slot in state.ordered_slots:
            if slot.slot_id in open_slots:
                state.open_blocks.append((slot.slot_id, block_start))

        # Charge this block's 30 minutes to every user holding a slot in this rotation before moving forward.
        for uid in rotation_users_in_block:
            state.fairness_seconds[uid] = state.fairness_seconds.get(uid, 0) + BLOCK_DURATION_SECONDS

    state.assignments.sort(key=lambda item: (item.block_start_utc, slot_rank_by_id[item.slot_id]))
    state.open_blocks.sort(key=lambda item: (item[1], slot_rank_by_id[item[0]]))
    return SchedulingPlan(
        assignments=tuple(state.assignments),
        open_blocks=tuple(state.open_blocks),
    )


def rank_fill_candidates(*, request: FillRankingRequest) -> tuple[RankedFillCandidate, ...]:
    """Ranks eligible cover/open-gap candidates for `request.target_block_utc`."""
    if not request.candidates:
        return ()

    _, user_busy_blocks, _ = _index_rotation_blocks(rotation_blocks=request.rotation_blocks)
    _add_external_busy_blocks(
        user_busy_blocks=user_busy_blocks,
        other_running_server_blocks=request.other_running_server_blocks,
        min_block_utc=min(floor_30m(ts=request.now_utc), request.target_block_utc),
    )
    fairness_seconds = _compute_fairness_seconds_before(
        base_rolling_seconds=request.rolling_7d_playtime_seconds,
        rotation_blocks=request.rotation_blocks,
        now_utc=request.now_utc,
        target_block_utc=request.target_block_utc,
    )

    ranked: list[RankedFillCandidate] = []
    for candidate in request.candidates:
        if request.holder_user_id is not None and candidate.user_id == request.holder_user_id:
            continue
        if candidate.user_id in request.excluded_user_ids:
            continue
        if request.target_block_utc not in candidate.available_blocks:
            continue
        if request.target_block_utc in candidate.opt_out_blocks:
            continue
        if request.target_block_utc in user_busy_blocks.get(candidate.user_id, ()):
            continue

        rank_key, recent_seconds, consecutive_blocks = _build_candidate_rank_key(
            candidate=candidate,
            fairness_seconds=fairness_seconds,
            block_start_utc=request.target_block_utc,
            user_busy_blocks=user_busy_blocks,
        )
        ranked.append(
            RankedFillCandidate(
                user_id=candidate.user_id,
                is_priority=(candidate.user_id in request.slot.priority_user_ids),
                fairness_seconds=recent_seconds,
                character_level=candidate.character_level,
                consecutive_available_blocks=consecutive_blocks,
                rank_key=rank_key,
            )
        )

    ranked.sort(key=lambda item: (0 if item.is_priority else 1, item.rank_key))
    return tuple(ranked)


def select_next_fill_ping_batch(
    *,
    ranked: Sequence[RankedFillCandidate],
    already_pinged_user_ids: Collection[int] = (),
    batch_size: int = FILL_PING_BATCH_SIZE,
) -> FillPingBatch:
    """Selects up to `batch_size` unpinged candidates in ranked order and reports the remainder."""
    resolved_batch_size = _validate_strict_int(value=batch_size, field_name="batch_size", min_value=1)
    pinged: set[int] = set()
    for uid in already_pinged_user_ids:
        validate_positive_snowflake(value=uid, field_name="already_pinged_user_id")
        pinged.add(uid)
    unpinged_ids = [candidate.user_id for candidate in ranked if candidate.user_id not in pinged]
    selected = tuple(unpinged_ids[:resolved_batch_size])
    remaining = max(0, len(unpinged_ids) - resolved_batch_size)
    return FillPingBatch(user_ids=selected, remaining_unpinged_count=remaining)
