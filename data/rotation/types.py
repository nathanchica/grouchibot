from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from data.common.validators import ensure_utc_datetime, validate_positive_snowflake
from data.party.constants import PartyAccess, PartyKind
from data.party.models import PartyMember
from data.rotation.constants import (
    MAX_SHIFT_DURATION_HOURS,
    MAX_STICKY_CLAIMABLE_GAPS,
    RotationCheckinStatus,
    RotationShiftSource,
    RotationStatus,
)
from data.rotation.models import (
    Rotation,
    RotationFillRequest,
    RotationOptOut,
    RotationShift,
    RotationSlot,
    RotationTeam,
)


@dataclass(frozen=True, slots=True)
class CachedChannelBinding:
    """In-memory snapshot linking one Discord channel to a party or rotation.

    Attributes:
        server_id: Discord server ID that owns the channel.
        channel_id: Bound Discord text channel or thread ID.
        party_id: Shared UUID primary key in `parties` (and `rotations` when kind is rotation).
        party_kind: Whether the row is a standard party or a rotation.
        alias: Lowercase alias of the party or rotation.
        rotation_status: Current status (`stopped` or `running`) for rotations, or `None` for standard parties.
    """

    server_id: int
    channel_id: int
    party_id: UUID
    party_kind: PartyKind
    alias: str
    rotation_status: RotationStatus | None = None

    def __post_init__(self) -> None:
        validate_positive_snowflake(value=self.server_id, field_name="server_id")
        validate_positive_snowflake(value=self.channel_id, field_name="channel_id")
        if not isinstance(self.alias, str) or not self.alias:
            raise ValueError("alias must be a non-empty string")
        if not isinstance(self.party_kind, PartyKind):
            raise ValueError("party_kind must be a PartyKind value")
        if self.party_kind is PartyKind.STANDARD:
            if self.rotation_status is not None:
                raise ValueError("rotation_status must be None for standard parties")
        elif not isinstance(self.rotation_status, RotationStatus):
            raise ValueError("rotation_status must be set to a RotationStatus value for rotations")

    @property
    def is_rotation(self) -> bool:
        """Returns True when this channel is bound to a rotation rather than a standard party."""
        return self.party_kind is PartyKind.ROTATION

    @property
    def is_running_rotation(self) -> bool:
        """Returns True when this channel is bound to a rotation that is currently running."""
        return self.party_kind is PartyKind.ROTATION and self.rotation_status is RotationStatus.RUNNING


@dataclass(frozen=True, slots=True)
class ClaimableGapDescriptor:
    """Summary of one open or cover-seeking shift gap shown on a sticky claim board.

    Attributes:
        slot_id: UUID of the rotation slot that needs coverage.
        team_name: Display name of the team owning the slot.
        slot_name: Display name of the slot.
        gap_start_utc: Start time of the claimable gap in UTC.
        gap_end_utc: End time of the claimable gap in UTC.
        is_seeking_fill: True when an assigned player requested cover or missed check-in.
        fill_request_id: UUID of the active fill request if one exists, otherwise `None`.
    """

    slot_id: UUID
    team_name: str
    slot_name: str
    gap_start_utc: datetime
    gap_end_utc: datetime
    is_seeking_fill: bool = False
    fill_request_id: UUID | None = None

    def __post_init__(self) -> None:
        start_utc = ensure_utc_datetime(self.gap_start_utc)
        end_utc = ensure_utc_datetime(self.gap_end_utc)
        if end_utc <= start_utc:
            raise ValueError("gap_end_utc must be after gap_start_utc")
        # Frozen dataclasses block normal assignment, so update normalized UTC timestamps via object.__setattr__.
        object.__setattr__(self, "gap_start_utc", start_utc)
        object.__setattr__(self, "gap_end_utc", end_utc)


@dataclass(frozen=True, slots=True)
class StickyChannelState:
    """In-memory state for a running rotation channel's bottom sticky claim message.

    Attributes:
        server_id: Discord server ID that owns the channel.
        channel_id: Bound Discord channel or thread ID where the sticky message lives.
        rotation_id: UUID of the running rotation.
        sticky_message_id: Discord message ID of the current sticky claim board.
        last_seen_message_id: Highest Discord message ID seen in the channel so far.
        claimable_gaps: Up to 25 prioritized active or imminent gaps shown on the board.
        has_multiple_teams: True when the rotation has more than one team (used to label options).
    """

    server_id: int
    channel_id: int
    rotation_id: UUID
    sticky_message_id: int
    last_seen_message_id: int
    claimable_gaps: tuple[ClaimableGapDescriptor, ...] = ()
    has_multiple_teams: bool = False

    def __post_init__(self) -> None:
        validate_positive_snowflake(value=self.server_id, field_name="server_id")
        validate_positive_snowflake(value=self.channel_id, field_name="channel_id")
        validate_positive_snowflake(value=self.sticky_message_id, field_name="sticky_message_id")
        validate_positive_snowflake(value=self.last_seen_message_id, field_name="last_seen_message_id")
        if len(self.claimable_gaps) > MAX_STICKY_CLAIMABLE_GAPS:
            raise ValueError(f"claimable_gaps cannot exceed {MAX_STICKY_CLAIMABLE_GAPS} entries")


@dataclass(frozen=True, slots=True)
class RotationSlotSummary:
    """Compact summary of one configured map slot inside a rotation team."""

    slot_id: UUID
    team_id: UUID
    name: str
    sort_order: int
    seeded_user_id: int | None = None
    seeded_duration_seconds: int | None = None
    priority_count: int = 0
    active_user_id: int | None = None
    active_checkin_status: RotationCheckinStatus | None = None


@dataclass(frozen=True, slots=True)
class RotationTeamSummary:
    """Compact summary of one configured team inside a rotation."""

    team_id: UUID
    name: str
    sort_order: int
    slot_count: int
    slots: tuple[RotationSlotSummary, ...] = ()
    seeded_slot_count: int = 0
    active_slot_count: int = 0


@dataclass(frozen=True, slots=True)
class RotationTeamAutocompleteEntry:
    """Lightweight team projection returned by channel-scoped autocomplete queries."""

    team_id: UUID
    name: str
    sort_order: int


@dataclass(frozen=True, slots=True)
class RotationSlotAutocompleteEntry:
    """Lightweight slot projection returned by channel-scoped autocomplete queries."""

    slot_id: UUID
    team_id: UUID
    team_name: str
    slot_name: str
    team_sort_order: int
    slot_sort_order: int


@dataclass(frozen=True, slots=True)
class RotationListEntry:
    """Compact rotation summary row used for paginated server lists."""

    rotation_id: UUID
    server_id: int
    name: str
    alias: str
    access: PartyAccess
    channel_id: int
    status: RotationStatus
    team_count: int
    slot_count: int
    member_count: int
    leader_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class RotationListPage:
    """Paginated slice of rotations for a server sorted alphabetically by alias."""

    entries: tuple[RotationListEntry, ...]
    page: int
    page_size: int
    total_count: int
    total_pages: int


@dataclass(frozen=True, slots=True)
class RotationSummary:
    """Metadata, status, leaders, roster count, and team summaries for a rotation."""

    rotation_id: UUID
    server_id: int
    name: str
    alias: str
    access: PartyAccess
    description: str | None
    role_id: int | None
    channel_id: int
    status: RotationStatus
    horizon_end_utc: datetime | None
    sticky_message_id: int | None
    started_at: datetime | None
    leader_ids: tuple[int, ...]
    member_count: int
    teams: tuple[RotationTeamSummary, ...] = ()
    is_member: bool = False

    @property
    def team_count(self) -> int:
        """Returns the number of configured teams in this rotation."""
        return len(self.teams)

    @property
    def slot_count(self) -> int:
        """Returns the total number of configured slots across all teams."""
        return sum(team.slot_count for team in self.teams)


@dataclass(frozen=True, slots=True)
class RotationTeamInspectorSnapshot:
    """Single-transaction snapshot of a rotation summary and one inspected team's slots."""

    summary: RotationSummary
    team: RotationTeamSummary | None = None
    slots: tuple[RotationSlotSummary, ...] = ()
    missing_team_name: str | None = None


@dataclass(frozen=True, slots=True)
class RotationMembersPage:
    """Paginated slice of roster members for a rotation."""

    members: tuple[PartyMember, ...]
    page: int
    page_size: int
    total_count: int
    total_pages: int


@dataclass(frozen=True, slots=True)
class CreateRotationMembersResult:
    """Outcome of adding one or more members to a rotation roster."""

    rotation: Rotation
    created_user_ids: tuple[int, ...]
    skipped_user_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class VacatedRotationShift:
    """Details of an active or upcoming shift truncated or deleted during roster removal."""

    shift_id: UUID
    slot_id: UUID
    user_id: int
    original_start_utc: datetime
    original_end_utc: datetime
    vacated_start_utc: datetime
    vacated_end_utc: datetime
    was_active: bool
    checkin_status: RotationCheckinStatus
    checkin_message_id: int | None = None

    def __post_init__(self) -> None:
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        if self.checkin_message_id is not None:
            validate_positive_snowflake(value=self.checkin_message_id, field_name="checkin_message_id")
        orig_start = ensure_utc_datetime(self.original_start_utc)
        orig_end = ensure_utc_datetime(self.original_end_utc)
        vac_start = ensure_utc_datetime(self.vacated_start_utc)
        vac_end = ensure_utc_datetime(self.vacated_end_utc)
        if orig_end <= orig_start:
            raise ValueError("original_end_utc must be after original_start_utc")
        if vac_end <= vac_start:
            raise ValueError("vacated_end_utc must be after vacated_start_utc")
        # Frozen dataclasses block normal assignment, so update normalized UTC timestamps via object.__setattr__.
        object.__setattr__(self, "original_start_utc", orig_start)
        object.__setattr__(self, "original_end_utc", orig_end)
        object.__setattr__(self, "vacated_start_utc", vac_start)
        object.__setattr__(self, "vacated_end_utc", vac_end)


@dataclass(frozen=True, slots=True)
class RemoveRotationMemberResult:
    """Outcome of removing a member from a rotation roster and cleaning up related state."""

    rotation: Rotation
    removed: bool
    priorities_deleted: int = 0
    cleared_seed_slot_ids: tuple[UUID, ...] = ()
    vacated_shifts: tuple[VacatedRotationShift, ...] = ()


@dataclass(frozen=True, slots=True)
class CreateRotationLeadersResult:
    """Outcome of promoting one or more users to rotation leader."""

    rotation: Rotation
    created_user_ids: tuple[int, ...]
    skipped_user_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class DeleteRotationLeadersResult:
    """Outcome of demoting one or more rotation leaders."""

    rotation: Rotation
    deleted_user_ids: tuple[int, ...]
    skipped_user_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class CreateRotationTeamResult:
    """Outcome of adding a new team to a rotation."""

    rotation: Rotation
    team: RotationTeam


@dataclass(frozen=True, slots=True)
class RenameRotationTeamResult:
    """Outcome of renaming an existing rotation team."""

    rotation: Rotation
    team: RotationTeam
    previous_name: str


@dataclass(frozen=True, slots=True)
class DeleteRotationTeamResult:
    """Outcome of deleting a rotation team and its cascading slots."""

    rotation: Rotation
    deleted_team: RotationTeam
    deleted_slot_count: int


@dataclass(frozen=True, slots=True)
class CreateRotationSlotResult:
    """Outcome of adding a new slot to a rotation team."""

    rotation: Rotation
    team: RotationTeam
    slot: RotationSlot


@dataclass(frozen=True, slots=True)
class RenameRotationSlotResult:
    """Outcome of renaming an existing rotation slot."""

    rotation: Rotation
    team: RotationTeam
    slot: RotationSlot
    previous_name: str


@dataclass(frozen=True, slots=True)
class DeleteRotationSlotResult:
    """Outcome of deleting a rotation slot."""

    rotation: Rotation
    team: RotationTeam
    deleted_slot: RotationSlot


@dataclass(frozen=True, slots=True)
class SetRotationSlotPrioritiesResult:
    """Outcome of atomically replacing a slot's priority member list."""

    rotation: Rotation
    slot: RotationSlot
    priority_user_ids: tuple[int, ...]
    previous_priority_user_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class RotationShiftWrite:
    """Immutable descriptor for a new rotation shift row to insert."""

    slot_id: UUID
    user_id: int
    start_utc: datetime
    end_utc: datetime
    source: RotationShiftSource
    checkin_status: RotationCheckinStatus

    def __post_init__(self) -> None:
        if not isinstance(self.slot_id, UUID):
            raise ValueError("slot_id must be a UUID")
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        if not isinstance(self.source, RotationShiftSource):
            raise ValueError("source must be a RotationShiftSource value")
        if not isinstance(self.checkin_status, RotationCheckinStatus):
            raise ValueError("checkin_status must be a RotationCheckinStatus value")

        start_utc = ensure_utc_datetime(self.start_utc)
        end_utc = ensure_utc_datetime(self.end_utc)
        if end_utc <= start_utc:
            raise ValueError("end_utc must be after start_utc")
        if end_utc - start_utc > timedelta(hours=MAX_SHIFT_DURATION_HOURS):
            raise ValueError(f"Shift duration cannot exceed {MAX_SHIFT_DURATION_HOURS} hours")

        # Frozen dataclasses block normal assignment, so update normalized UTC timestamps via object.__setattr__.
        object.__setattr__(self, "start_utc", start_utc)
        object.__setattr__(self, "end_utc", end_utc)


@dataclass(frozen=True, slots=True)
class RotationShiftEndUpdate:
    """Immutable descriptor for trimming or extending an existing shift's end_utc in place."""

    shift_id: UUID
    new_end_utc: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.shift_id, UUID):
            raise ValueError("shift_id must be a UUID")
        new_end_utc = ensure_utc_datetime(self.new_end_utc)
        object.__setattr__(self, "new_end_utc", new_end_utc)


@dataclass(frozen=True, slots=True)
class RotationSchedulingSnapshot:
    """Batch-loaded scheduling snapshot for a rotation and its server-wide shift context."""

    rotation: Rotation
    rotation_shifts: tuple[RotationShift, ...] = ()
    other_running_server_shifts: tuple[RotationShift, ...] = ()
    opt_outs: tuple[RotationOptOut, ...] = ()


@dataclass(frozen=True, slots=True)
class RunningRotationRef:
    """Lightweight reference to a running rotation ordered deterministically by start time."""

    rotation_id: UUID
    started_at: datetime | None

    def __post_init__(self) -> None:
        if self.started_at is not None:
            object.__setattr__(self, "started_at", ensure_utc_datetime(self.started_at))


@dataclass(frozen=True, slots=True)
class SyncRotationShiftsResult:
    """Outcome of applying a GiST-safe shift diff and optional horizon update to a running rotation."""

    rotation: Rotation
    deleted_count: int
    updated_count: int
    inserted_shifts: tuple[RotationShift, ...] = ()


@dataclass(frozen=True, slots=True)
class StartRotationResult:
    """Outcome of atomically starting a rotation, clearing seeds, and inserting initial shifts."""

    rotation: Rotation
    cleared_seed_slot_ids: tuple[UUID, ...] = ()
    inserted_shifts: tuple[RotationShift, ...] = ()


@dataclass(frozen=True, slots=True)
class StopRotationResult:
    """Outcome of atomically stopping a rotation, truncating active shifts, and cleaning up state."""

    rotation: Rotation
    was_running: bool
    truncated_shift_count: int = 0
    deleted_future_shift_count: int = 0
    cancelled_fill_request_ids: tuple[UUID, ...] = ()
    deleted_opt_out_count: int = 0
    previous_sticky_message_id: int | None = None


@dataclass(frozen=True, slots=True)
class UserShiftOverlapConflict:
    """Details of an existing running shift that blocks a manual override for the same user."""

    rotation_id: UUID
    alias: str
    team_id: UUID
    team_name: str
    slot_id: UUID
    slot_name: str
    start_utc: datetime
    end_utc: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.rotation_id, UUID):
            raise ValueError("rotation_id must be a UUID")
        if not isinstance(self.team_id, UUID):
            raise ValueError("team_id must be a UUID")
        if not isinstance(self.slot_id, UUID):
            raise ValueError("slot_id must be a UUID")
        start_utc = ensure_utc_datetime(self.start_utc)
        end_utc = ensure_utc_datetime(self.end_utc)
        if end_utc <= start_utc:
            raise ValueError("end_utc must be after start_utc")
        # Frozen dataclasses block normal assignment, so update normalized UTC timestamps via object.__setattr__.
        object.__setattr__(self, "start_utc", start_utc)
        object.__setattr__(self, "end_utc", end_utc)


@dataclass(frozen=True, slots=True)
class DisplacedRotationShift:
    """Details of an upcoming or active shift overwritten or trimmed during a manual slot override."""

    shift_id: UUID
    team_id: UUID
    team_name: str
    slot_id: UUID
    slot_name: str
    user_id: int
    displaced_start_utc: datetime
    displaced_end_utc: datetime
    original_start_utc: datetime
    original_end_utc: datetime
    checkin_message_id: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.shift_id, UUID):
            raise ValueError("shift_id must be a UUID")
        if not isinstance(self.team_id, UUID):
            raise ValueError("team_id must be a UUID")
        if not isinstance(self.slot_id, UUID):
            raise ValueError("slot_id must be a UUID")
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        if self.checkin_message_id is not None:
            validate_positive_snowflake(value=self.checkin_message_id, field_name="checkin_message_id")
        disp_start = ensure_utc_datetime(self.displaced_start_utc)
        disp_end = ensure_utc_datetime(self.displaced_end_utc)
        orig_start = ensure_utc_datetime(self.original_start_utc)
        orig_end = ensure_utc_datetime(self.original_end_utc)
        if disp_end <= disp_start:
            raise ValueError("displaced_end_utc must be after displaced_start_utc")
        if orig_end <= orig_start:
            raise ValueError("original_end_utc must be after original_start_utc")
        if disp_start < orig_start or disp_end > orig_end:
            raise ValueError("displaced interval must fall within [original_start_utc, original_end_utc)")
        # Frozen dataclasses block normal assignment, so update normalized UTC timestamps via object.__setattr__.
        object.__setattr__(self, "displaced_start_utc", disp_start)
        object.__setattr__(self, "displaced_end_utc", disp_end)
        object.__setattr__(self, "original_start_utc", orig_start)
        object.__setattr__(self, "original_end_utc", orig_end)


@dataclass(frozen=True, slots=True)
class SlotIntervalOverrideResult:
    """Executor-level result of overwriting a time interval on a single slot with a manual shift."""

    inserted_shift: RotationShift
    displaced_shifts: tuple[DisplacedRotationShift, ...] = ()
    cancelled_fill_request_ids: tuple[UUID, ...] = ()
    cancelled_fill_prompt_message_ids: tuple[int, ...] = ()
    superseded_checkin_message_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class VacateSlotChainResult:
    """Executor-level result of vacating a contiguous same-user shift chain on a slot."""

    removed_user_id: int
    vacated_start_utc: datetime
    vacated_end_utc: datetime
    opt_out_id: UUID
    cancelled_fill_request_ids: tuple[UUID, ...] = ()
    cancelled_fill_prompt_message_ids: tuple[int, ...] = ()
    superseded_checkin_message_ids: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        vac_start, vac_end = _validate_vacate_fields(
            removed_user_id=self.removed_user_id,
            opt_out_id=self.opt_out_id,
            vacated_start_utc=self.vacated_start_utc,
            vacated_end_utc=self.vacated_end_utc,
        )
        object.__setattr__(self, "vacated_start_utc", vac_start)
        object.__setattr__(self, "vacated_end_utc", vac_end)


@dataclass(frozen=True, slots=True)
class TwoSlotSwapResult:
    """Executor-level result of immediately swapping active chains between two rotation slots."""

    moved_from_a_user_id: int | None
    moved_from_a_end_utc: datetime | None
    moved_from_b_user_id: int | None
    moved_from_b_end_utc: datetime | None
    inserted_shifts: tuple[RotationShift, ...] = ()
    displaced_shifts: tuple[DisplacedRotationShift, ...] = ()
    cancelled_fill_request_ids: tuple[UUID, ...] = ()
    cancelled_fill_prompt_message_ids: tuple[int, ...] = ()
    superseded_checkin_message_ids: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        end_a = _validate_optional_swap_leg(
            user_id=self.moved_from_a_user_id,
            end_utc=self.moved_from_a_end_utc,
            leg_label="a",
        )
        end_b = _validate_optional_swap_leg(
            user_id=self.moved_from_b_user_id,
            end_utc=self.moved_from_b_end_utc,
            leg_label="b",
        )
        if end_a is not None:
            object.__setattr__(self, "moved_from_a_end_utc", end_a)
        if end_b is not None:
            object.__setattr__(self, "moved_from_b_end_utc", end_b)


@dataclass(frozen=True, slots=True)
class SetRotationSlotSeedResult:
    """Outcome of setting or updating a pre-start seed assignment on a stopped rotation slot."""

    rotation: Rotation
    team: RotationTeam
    slot: RotationSlot
    seeded_user_id: int
    seeded_duration_seconds: int | None
    previous_seeded_user_id: int | None


@dataclass(frozen=True, slots=True)
class ClearRotationSlotSeedResult:
    """Outcome of clearing a pre-start seed assignment from a stopped rotation slot."""

    rotation: Rotation
    team: RotationTeam
    slot: RotationSlot
    cleared: bool
    previous_seeded_user_id: int | None


@dataclass(frozen=True, slots=True)
class ApplyRotationSlotAssignResult:
    """Outcome of applying a manual slot assignment onto a running rotation."""

    rotation: Rotation
    team: RotationTeam
    slot: RotationSlot
    inserted_shift: RotationShift
    displaced_shifts: tuple[DisplacedRotationShift, ...] = ()
    cancelled_fill_request_ids: tuple[UUID, ...] = ()
    cancelled_fill_prompt_message_ids: tuple[int, ...] = ()
    superseded_checkin_message_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class ApplyRotationSlotUnassignResult:
    """Outcome of vacating a contiguous shift chain and recording a `slot_unassigned` opt-out."""

    rotation: Rotation
    team: RotationTeam
    slot: RotationSlot
    removed_user_id: int
    vacated_start_utc: datetime
    vacated_end_utc: datetime
    opt_out_id: UUID
    cancelled_fill_request_ids: tuple[UUID, ...] = ()
    cancelled_fill_prompt_message_ids: tuple[int, ...] = ()
    superseded_checkin_message_ids: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        vac_start, vac_end = _validate_vacate_fields(
            removed_user_id=self.removed_user_id,
            opt_out_id=self.opt_out_id,
            vacated_start_utc=self.vacated_start_utc,
            vacated_end_utc=self.vacated_end_utc,
        )
        object.__setattr__(self, "vacated_start_utc", vac_start)
        object.__setattr__(self, "vacated_end_utc", vac_end)


@dataclass(frozen=True, slots=True)
class ApplyRotationSlotSwapResult:
    """Outcome of immediately swapping active chains between two slots in a running rotation."""

    rotation: Rotation
    team_a: RotationTeam
    slot_a: RotationSlot
    team_b: RotationTeam
    slot_b: RotationSlot
    moved_from_a_user_id: int | None
    moved_from_a_end_utc: datetime | None
    moved_from_b_user_id: int | None
    moved_from_b_end_utc: datetime | None
    inserted_shifts: tuple[RotationShift, ...] = ()
    displaced_shifts: tuple[DisplacedRotationShift, ...] = ()
    cancelled_fill_request_ids: tuple[UUID, ...] = ()
    cancelled_fill_prompt_message_ids: tuple[int, ...] = ()
    superseded_checkin_message_ids: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        end_a = _validate_optional_swap_leg(
            user_id=self.moved_from_a_user_id,
            end_utc=self.moved_from_a_end_utc,
            leg_label="a",
        )
        end_b = _validate_optional_swap_leg(
            user_id=self.moved_from_b_user_id,
            end_utc=self.moved_from_b_end_utc,
            leg_label="b",
        )
        if end_a is not None:
            object.__setattr__(self, "moved_from_a_end_utc", end_a)
        if end_b is not None:
            object.__setattr__(self, "moved_from_b_end_utc", end_b)


@dataclass(frozen=True, slots=True)
class UserRotationRef:
    """Cross-server reference to a rotation where a user is on the roster or holds a shift."""

    server_id: int
    rotation_id: UUID
    status: RotationStatus
    started_at: datetime | None
    is_roster_member: bool
    has_active_or_future_shift: bool

    def __post_init__(self) -> None:
        validate_positive_snowflake(value=self.server_id, field_name="server_id")
        normalized_started_at = _validate_rotation_ref_fields(
            rotation_id=self.rotation_id,
            status=self.status,
            started_at=self.started_at,
        )
        if normalized_started_at is not None:
            object.__setattr__(self, "started_at", normalized_started_at)


@dataclass(frozen=True, slots=True)
class GuildRotationMemberEntry:
    """Permanent roster member entry for a rotation within a server."""

    rotation_id: UUID
    status: RotationStatus
    started_at: datetime | None
    user_id: int

    def __post_init__(self) -> None:
        normalized_started_at = _validate_rotation_ref_fields(
            rotation_id=self.rotation_id,
            status=self.status,
            started_at=self.started_at,
        )
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        if normalized_started_at is not None:
            object.__setattr__(self, "started_at", normalized_started_at)


@dataclass(frozen=True, slots=True)
class VacateRotationShiftsForUsersResult:
    """Outcome of vacating active and upcoming shifts for one or more users in a rotation."""

    rotation: Rotation
    vacated_shifts: tuple[VacatedRotationShift, ...] = ()


@dataclass(frozen=True, slots=True)
class MarkShiftCheckinPingedResult:
    """Outcome of transitioning a pending shift to `pinged` with its Discord message ID."""

    rotation: Rotation
    shift: RotationShift


@dataclass(frozen=True, slots=True)
class ConfirmShiftCheckinResult:
    """Outcome of confirming a `pinged` handover check-in."""

    rotation: Rotation
    shift: RotationShift
    checkin_message_id: int | None


@dataclass(frozen=True, slots=True)
class DeclineShiftCheckinResult:
    """Outcome of declining a `pinged` handover check-in and vacating its contiguous chain."""

    rotation: Rotation
    slot_id: UUID
    user_id: int
    chain_start_utc: datetime
    chain_end_utc: datetime
    deleted_shift_ids: tuple[UUID, ...]
    checkin_message_id: int | None
    superseded_checkin_message_ids: tuple[int, ...] = ()
    cancelled_fill_prompt_message_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class AutoVacateUnconfirmedNoShowResult:
    """Outcome of auto-vacating an unconfirmed `seeking_fill` shift at T+15m."""

    rotation: Rotation
    shift_id: UUID
    slot_id: UUID
    user_id: int
    fill_request: RotationFillRequest


@dataclass(frozen=True, slots=True)
class UserCoverTargetChain:
    """Active or earliest upcoming contiguous shift chain eligible for `/rotation cover`."""

    rotation_id: UUID
    team_id: UUID
    team_name: str
    slot_id: UUID
    slot_name: str
    user_id: int
    chain_start_utc: datetime
    chain_end_utc: datetime
    is_active: bool
    shift_ids: tuple[UUID, ...]

    def __post_init__(self) -> None:
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        norm_start = ensure_utc_datetime(self.chain_start_utc)
        norm_end = ensure_utc_datetime(self.chain_end_utc)
        if norm_end <= norm_start:
            raise ValueError("chain_end_utc must be after chain_start_utc")
        object.__setattr__(self, "chain_start_utc", norm_start)
        object.__setattr__(self, "chain_end_utc", norm_end)


@dataclass(frozen=True, slots=True)
class ReleaseShiftChainForCoverResult:
    """Outcome of releasing a future shift chain (`>= ceil_30m(now + 15m)`) for `/rotation cover`."""

    rotation: Rotation
    slot_id: UUID
    user_id: int
    effective_cutoff_utc: datetime
    chain_start_utc: datetime
    chain_end_utc: datetime
    superseded_checkin_message_ids: tuple[int, ...] = ()
    cancelled_fill_prompt_message_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class PrepareSeekingFillTailResult:
    """Outcome of recording an opt-out and clearing the unlocked tail before `seeking_fill` recompute."""

    rotation: Rotation
    slot_id: UUID
    user_id: int
    opt_out_start_utc: datetime
    chain_end_utc: datetime
    tail_cutoff_utc: datetime
    deleted_shift_ids: tuple[UUID, ...] = ()
    trimmed_shift_id: UUID | None = None
    superseded_checkin_message_ids: tuple[int, ...] = ()
    cancelled_fill_prompt_message_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class FinalizeSeekingFillResult:
    """Outcome of coalescing a `seeking_fill` shift and creating its 1:1 active fill request."""

    rotation: Rotation
    shift: RotationShift
    fill_request: RotationFillRequest
    superseded_checkin_message_ids: tuple[int, ...] = ()
    cancelled_fill_prompt_message_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class CreateOpenSlotFillRequestResult:
    """Outcome of creating or coalescing an open-slot (`shift_id IS NULL`) active fill request."""

    rotation: Rotation
    fill_request: RotationFillRequest
    coalesced: bool
    cancelled_fill_prompt_message_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class RecordFillEscalationBatchResult:
    """Outcome of recording a 10-player fill escalation batch on an active fill request."""

    rotation: Rotation
    fill_request: RotationFillRequest
    previous_prompt_message_id: int | None


@dataclass(frozen=True, slots=True)
class KeepSeekingFillShiftResult:
    """Outcome of the shift holder clicking `Keep Shift` on a `seeking_fill` fill card."""

    rotation: Rotation
    shift: RotationShift
    fill_request_id: UUID
    prompt_message_id: int | None
    cleared_opt_out_count: int


@dataclass(frozen=True, slots=True)
class DropSeekingFillShiftResult:
    """Outcome of dropping a `seeking_fill` shift and detaching or closing its fill request."""

    rotation: Rotation
    slot_id: UUID
    user_id: int
    dropped_at: datetime
    fill_request: RotationFillRequest
    fill_request_closed: bool
    prompt_message_id: int | None


@dataclass(frozen=True, slots=True)
class DeclinedShiftCheckinData:
    """Executor return payload for declining a `pinged` handover check-in."""

    slot_id: UUID
    chain_start_utc: datetime
    chain_end_utc: datetime
    deleted_shift_ids: tuple[UUID, ...]
    checkin_message_id: int | None
    superseded_checkin_message_ids: tuple[int, ...] = ()
    cancelled_fill_prompt_message_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class PreparedSeekingFillTailData:
    """Executor return payload for clearing the unlocked tail before `seeking_fill` recompute."""

    deleted_shift_ids: tuple[UUID, ...] = ()
    trimmed_shift_id: UUID | None = None
    superseded_checkin_message_ids: tuple[int, ...] = ()
    cancelled_fill_prompt_message_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class DroppedSeekingFillShiftData:
    """Executor return payload for dropping a `seeking_fill` shift."""

    slot_id: UUID
    user_id: int
    fill_request: RotationFillRequest
    fill_request_closed: bool
    prompt_message_id: int | None


@dataclass(frozen=True, slots=True)
class ClaimedRotationGapData:
    """Executor return payload for claiming an open or `seeking_fill` rotation gap."""

    shift: RotationShift
    relieved_user_id: int | None
    claim_start_utc: datetime
    claim_end_utc: datetime
    fill_request: RotationFillRequest | None
    fill_request_closed: bool
    prompt_message_id: int | None
    superseded_checkin_message_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class ClaimRotationGapResult:
    """Outcome of atomically claiming an open or `seeking_fill` rotation gap."""

    rotation: Rotation
    shift: RotationShift
    slot_id: UUID
    claimer_user_id: int
    relieved_user_id: int | None
    claim_start_utc: datetime
    claim_end_utc: datetime
    fill_request: RotationFillRequest | None
    fill_request_closed: bool
    prompt_message_id: int | None
    superseded_checkin_message_ids: tuple[int, ...] = ()


def _validate_rotation_ref_fields(
    *,
    rotation_id: UUID,
    status: RotationStatus,
    started_at: datetime | None,
) -> datetime | None:
    """Validates shared rotation reference fields and normalizes `started_at` to UTC."""
    if not isinstance(rotation_id, UUID):
        raise ValueError("rotation_id must be a UUID")
    if not isinstance(status, RotationStatus):
        raise ValueError("status must be a RotationStatus value")
    if started_at is None:
        return None
    return ensure_utc_datetime(started_at)


def _validate_vacate_fields(
    *,
    removed_user_id: int,
    opt_out_id: UUID,
    vacated_start_utc: datetime,
    vacated_end_utc: datetime,
) -> tuple[datetime, datetime]:
    """Validates common fields on slot-unassign result DTOs and returns normalized UTC bounds."""
    validate_positive_snowflake(value=removed_user_id, field_name="removed_user_id")
    if not isinstance(opt_out_id, UUID):
        raise ValueError("opt_out_id must be a UUID")
    vac_start = ensure_utc_datetime(vacated_start_utc)
    vac_end = ensure_utc_datetime(vacated_end_utc)
    if vac_end <= vac_start:
        raise ValueError("vacated_end_utc must be after vacated_start_utc")
    return vac_start, vac_end


def _validate_optional_swap_leg(
    *,
    user_id: int | None,
    end_utc: datetime | None,
    leg_label: str,
) -> datetime | None:
    """Validates that a swap leg has both user_id and end_utc set together, or neither."""
    if (user_id is None) != (end_utc is None):
        raise ValueError(f"moved_from_{leg_label}_user_id and moved_from_{leg_label}_end_utc must both be set or None")
    if user_id is None or end_utc is None:
        return None
    validate_positive_snowflake(value=user_id, field_name=f"moved_from_{leg_label}_user_id")
    return ensure_utc_datetime(end_utc)
