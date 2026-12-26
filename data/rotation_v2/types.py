"""Lightweight frozen dataclass DTOs returned by the rotation v2 data layer."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from data.common.validators import ensure_utc_datetime
from data.rotation_v2.constants import (
    RotationAccess,
    RotationBlockSource,
    RotationBlockState,
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationOptOutReason,
    RotationPlaytimeEndReason,
    RotationStatus,
    RotationWakeKind,
)
from data.rotation_v2.grid import BLOCK_STEP


@dataclass(frozen=True, slots=True)
class RotationRecord:
    """Immutable snapshot of a rotation configuration and lifecycle row."""

    id: UUID
    server_id: int
    channel_id: int
    name: str
    alias: str
    access: RotationAccess
    description: str | None
    role_id: int | None
    status: RotationStatus
    horizon_end_utc: datetime | None
    sticky_message_id: int | None
    started_at: datetime | None
    created_by: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class RotationLeaderRecord:
    """Immutable snapshot of a rotation leader association."""

    rotation_id: UUID
    user_id: int
    promoted_at: datetime
    sort_order: int


@dataclass(frozen=True, slots=True)
class RotationMemberRecord:
    """Immutable snapshot of a rotation roster membership."""

    rotation_id: UUID
    user_id: int
    joined_at: datetime
    sort_order: int


@dataclass(frozen=True, slots=True)
class RotationTeamRecord:
    """Immutable snapshot of a named team inside a rotation."""

    id: UUID
    rotation_id: UUID
    name: str
    sort_order: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class RotationSlotRecord:
    """Immutable snapshot of a named map slot inside a rotation team."""

    id: UUID
    rotation_id: UUID
    team_id: UUID
    name: str
    sort_order: int
    seeded_user_id: int | None
    seeded_block_count: int | None
    priority_user_ids: tuple[int, ...]
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class RotationBlockRecord:
    """Immutable snapshot of one assigned 30-minute UTC rotation block."""

    slot_id: UUID
    block_start_utc: datetime
    rotation_id: UUID
    server_id: int
    user_id: int
    source: RotationBlockSource
    state: RotationBlockState
    starts_new_stint: bool
    created_at: datetime
    updated_at: datetime

    @property
    def block_end_utc(self) -> datetime:
        """Returns the exclusive UTC end boundary for this 30-minute block."""
        return self.block_start_utc + BLOCK_STEP


@dataclass(frozen=True, slots=True)
class RotationCheckinRecord:
    """Immutable snapshot of a 2-stage shift check-in record."""

    id: UUID
    rotation_id: UUID
    slot_id: UUID
    user_id: int
    shift_start_utc: datetime
    shift_end_utc: datetime
    status: RotationCheckinStatus
    message_id: int | None
    pinged_at: datetime
    deadline_at: datetime
    resolved_at: datetime | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class RotationFillRequestRecord:
    """Immutable snapshot of a Needs Cover or OPEN gap fill request."""

    id: UUID
    rotation_id: UUID
    slot_id: UUID
    holder_user_id: int | None
    requested_by_user_id: int | None
    reason: RotationFillReason
    gap_start_utc: datetime
    gap_end_utc: datetime
    current_target_block_utc: datetime
    status: RotationFillStatus
    pinged_user_ids: tuple[int, ...]
    next_ping_at: datetime | None
    prompt_message_id: int | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class RotationOptOutRecord:
    """Immutable snapshot of a single-block player opt-out."""

    rotation_id: UUID
    user_id: int
    block_start_utc: datetime
    reason: RotationOptOutReason
    created_at: datetime


@dataclass(frozen=True, slots=True)
class RotationPlaytimeSessionRecord:
    """Immutable snapshot of one second-accurate active playtime session."""

    id: UUID
    rotation_id: UUID
    server_id: int
    slot_id: UUID | None
    user_id: int
    started_at: datetime
    ended_at: datetime | None
    end_reason: RotationPlaytimeEndReason | None
    created_at: datetime

    @property
    def is_active(self) -> bool:
        """Returns True when this session has not ended yet."""
        return self.ended_at is None

    def elapsed_seconds(self, *, as_of_utc: datetime) -> int:
        """Computes non-negative whole elapsed seconds up to `ended_at` (or `as_of_utc` if still active)."""
        raw_end = self.ended_at if self.ended_at is not None else as_of_utc
        effective_end = ensure_utc_datetime(raw_end)
        started_at = ensure_utc_datetime(self.started_at)
        if effective_end <= started_at:
            return 0
        return int((effective_end - started_at).total_seconds())


@dataclass(frozen=True, slots=True)
class RotationPlaytimeTotalRecord:
    """Immutable snapshot of a player's permanent cumulative seconds in a rotation."""

    rotation_id: UUID
    user_id: int
    total_seconds: int
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class RotationSlotSummary:
    """Compact display summary for a slot inside a rotation team."""

    slot_id: UUID
    team_id: UUID
    name: str
    sort_order: int
    seeded_user_id: int | None = None
    seeded_block_count: int | None = None
    priority_count: int = 0
    active_user_id: int | None = None
    active_state: RotationBlockState | None = None


@dataclass(frozen=True, slots=True)
class RotationTeamSummary:
    """Compact display summary for a team inside a rotation."""

    team_id: UUID
    name: str
    sort_order: int
    slot_count: int
    slots: tuple[RotationSlotSummary, ...] = ()
    seeded_slot_count: int = 0
    active_slot_count: int = 0


@dataclass(frozen=True, slots=True)
class RotationSummary:
    """Full rotation overview projection for cards and command responses."""

    rotation: RotationRecord
    leader_ids: tuple[int, ...]
    member_count: int
    teams: tuple[RotationTeamSummary, ...] = ()
    is_member: bool = False

    @property
    def team_count(self) -> int:
        """Returns the number of configured teams."""
        return len(self.teams)

    @property
    def slot_count(self) -> int:
        """Returns the total number of configured slots across all teams."""
        return sum(team.slot_count for team in self.teams)


@dataclass(frozen=True, slots=True)
class RotationListEntry:
    """Compact rotation row used for paginated server lists."""

    rotation_id: UUID
    server_id: int
    channel_id: int
    name: str
    alias: str
    access: RotationAccess
    status: RotationStatus
    team_count: int
    slot_count: int
    member_count: int
    leader_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class RotationListPage:
    """Paginated slice of server rotations sorted by alias."""

    entries: tuple[RotationListEntry, ...]
    page: int
    page_size: int
    total_count: int
    total_pages: int


@dataclass(frozen=True, slots=True)
class RotationMembersPage:
    """Paginated slice of rotation roster members."""

    members: tuple[RotationMemberRecord, ...]
    page: int
    page_size: int
    total_count: int
    total_pages: int


@dataclass(frozen=True, slots=True)
class RotationTeamAutocompleteEntry:
    """Lightweight team projection for channel-scoped autocomplete."""

    team_id: UUID
    name: str
    sort_order: int


@dataclass(frozen=True, slots=True)
class RotationSlotAutocompleteEntry:
    """Lightweight slot projection for channel-scoped autocomplete."""

    slot_id: UUID
    team_id: UUID
    team_name: str
    slot_name: str
    team_sort_order: int
    slot_sort_order: int


@dataclass(frozen=True, slots=True)
class UserRotationMembershipRef:
    """Cross-server reference to a rotation where a user belongs or holds future blocks."""

    server_id: int
    rotation_id: UUID
    status: RotationStatus
    is_roster_member: bool
    has_active_or_future_blocks: bool
    started_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ServerRotationMemberRef:
    """Server-scoped reference to a rotation roster member for guild-wide reconciliation."""

    rotation_id: UUID
    user_id: int
    status: RotationStatus
    started_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class RunningRotationRef:
    """Lightweight reference to a running rotation ordered by start time."""

    rotation_id: UUID
    server_id: int
    channel_id: int
    alias: str
    horizon_end_utc: datetime
    sticky_message_id: int | None
    started_at: datetime


@dataclass(frozen=True, slots=True)
class RotationSchedulingSnapshot:
    """Batch-loaded snapshot used by the 30-minute auto-scheduler."""

    rotation: RotationRecord
    teams: tuple[RotationTeamRecord, ...]
    slots: tuple[RotationSlotRecord, ...]
    members: tuple[RotationMemberRecord, ...]
    rotation_blocks: tuple[RotationBlockRecord, ...] = ()
    other_running_server_blocks: tuple[RotationBlockRecord, ...] = ()
    opt_outs: tuple[RotationOptOutRecord, ...] = ()
    rolling_7d_playtime_seconds: tuple[tuple[int, int], ...] = ()


@dataclass(frozen=True, slots=True)
class CachedRotationChannelBinding:
    """Authoritative in-memory binding from a Discord channel to a rotation."""

    server_id: int
    channel_id: int
    rotation_id: UUID
    alias: str
    status: RotationStatus

    @property
    def is_running(self) -> bool:
        """Returns True when the bound rotation is currently running."""
        return self.status is RotationStatus.RUNNING


@dataclass(frozen=True, slots=True)
class NextWakeDescriptor:
    """Earliest pending scheduler wake returned from persisted rotation state."""

    wake_kind: RotationWakeKind
    wake_at_utc: datetime
    rotation_id: UUID | None = None
    target_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class RotationPruneResult:
    """Row counts removed by historical rotation v2 pruning."""

    deleted_blocks_count: int = 0
    deleted_checkins_count: int = 0
    deleted_fill_requests_count: int = 0
    deleted_opt_outs_count: int = 0
    deleted_playtime_sessions_count: int = 0


@dataclass(frozen=True, slots=True)
class RosterBatchResult:
    """Outcome of adding or removing a batch of leader or roster user IDs."""

    rotation_id: UUID
    changed_user_ids: tuple[int, ...]
    skipped_user_ids: tuple[int, ...]
