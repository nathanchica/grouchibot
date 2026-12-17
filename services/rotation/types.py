from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Final, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from data.classicrank.types import ClassicRankCharacter
from data.common.validators import ensure_utc_datetime, validate_positive_snowflake
from data.party.constants import PartyAccess
from data.party.models import PartyMember
from data.party.validators import (
    PartyAccessField,
    PartyAlias,
    PartyDescription,
    PartyName,
    UnsetOrPartyAccess,
    UnsetOrPartyAlias,
    UnsetOrPartyDescription,
    UnsetOrPartyName,
)
from data.rotation.models import Rotation, RotationSlot, RotationTeam
from data.rotation.types import (
    RotationListPage,
    RotationMembersPage,
    RotationSlotAutocompleteEntry,
    RotationSlotSummary,
    RotationSummary,
    RotationTeamSummary,
    VacatedRotationShift,
)
from services.context import GuildContext
from services.party.types import DEFAULT_PARTY_LOCKS, PartyRoleWarningCode
from utils.lock import KeyedAsyncLock
from utils.types import UNSET

type RotationId = UUID


def _normalize_uuid(value: object, *, field_name: str) -> UUID:
    """Normalizes a UUID or UUID string into a `UUID` instance."""
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        try:
            return UUID(stripped)
        except ValueError:
            pass
    raise ValueError(f"{field_name} must be a valid UUID, got {value!r}")


def normalize_rotation_id(value: object) -> RotationId:
    """Normalizes a rotation identifier into a `UUID`."""
    return _normalize_uuid(value, field_name="rotation_id")


# Per-server lock keyed by guild_id so cross-rotation exclusivity and mutations serialize safely.
DEFAULT_ROTATION_LOCKS: Final[KeyedAsyncLock[int]] = KeyedAsyncLock()

RotationAutocompleteScope = Literal["all", "admin"]
RotationChannelAutocompleteScope = Literal["all", "leader_or_admin"]
SkippedSeedReason = Literal["not_member", "departed", "restricted", "prerequisites_not_met", "already_booked"]
VacatedGapReason = Literal["restricted", "ineligible", "departed"]


@dataclass(frozen=True, slots=True)
class RotationActionContext(GuildContext):
    """GuildContext extended with per-server rotation locks and per-party role locks."""

    locks: KeyedAsyncLock[int] = DEFAULT_ROTATION_LOCKS
    role_locks: KeyedAsyncLock[tuple[int, str]] = DEFAULT_PARTY_LOCKS


@dataclass(frozen=True, slots=True)
class RotationRef:
    """Unambiguous rotation lookup target: `rotation_id`, `alias`, or bound `channel_id`."""

    rotation_id: RotationId | None = None
    alias: str | None = None
    channel_id: int | None = None

    def __post_init__(self) -> None:
        provided_count = sum(value is not None for value in (self.rotation_id, self.alias, self.channel_id))
        if provided_count != 1:
            raise ValueError("Exactly one of rotation_id, alias, or channel_id must be provided")
        if self.rotation_id is not None and not isinstance(self.rotation_id, UUID):
            object.__setattr__(self, "rotation_id", normalize_rotation_id(self.rotation_id))
        if self.channel_id is not None:
            validate_positive_snowflake(value=self.channel_id, field_name="channel_id")

    @classmethod
    def by_id(cls, rotation_id: RotationId | str) -> Self:
        """Creates a RotationRef targeting an immutable rotation UUID."""
        return cls(rotation_id=normalize_rotation_id(rotation_id))

    @classmethod
    def by_alias(cls, alias: str) -> Self:
        """Creates a RotationRef targeting a user-supplied rotation alias."""
        return cls(alias=alias)

    @classmethod
    def by_channel(cls, channel_id: int) -> Self:
        """Creates a RotationRef targeting a bound Discord channel or thread ID."""
        return cls(channel_id=channel_id)


@dataclass(frozen=True, slots=True)
class TeamRef:
    """Unambiguous team lookup target: `team_id` or `name`."""

    team_id: UUID | None = None
    name: str | None = None

    def __post_init__(self) -> None:
        provided_count = sum(value is not None for value in (self.team_id, self.name))
        if provided_count != 1:
            raise ValueError("Exactly one of team_id or name must be provided")
        if self.team_id is not None and not isinstance(self.team_id, UUID):
            object.__setattr__(self, "team_id", _normalize_uuid(self.team_id, field_name="team_id"))

    @classmethod
    def by_id(cls, team_id: UUID | str) -> Self:
        """Creates a TeamRef targeting an immutable team UUID."""
        return cls(team_id=_normalize_uuid(team_id, field_name="team_id"))

    @classmethod
    def by_name(cls, name: str) -> Self:
        """Creates a TeamRef targeting a user-supplied team name."""
        return cls(name=name)


@dataclass(frozen=True, slots=True)
class SlotRef:
    """Unambiguous slot lookup target: `slot_id` or `name`."""

    slot_id: UUID | None = None
    name: str | None = None

    def __post_init__(self) -> None:
        provided_count = sum(value is not None for value in (self.slot_id, self.name))
        if provided_count != 1:
            raise ValueError("Exactly one of slot_id or name must be provided")
        if self.slot_id is not None and not isinstance(self.slot_id, UUID):
            object.__setattr__(self, "slot_id", _normalize_uuid(self.slot_id, field_name="slot_id"))

    @classmethod
    def by_id(cls, slot_id: UUID | str) -> Self:
        """Creates a SlotRef targeting an immutable slot UUID."""
        return cls(slot_id=_normalize_uuid(slot_id, field_name="slot_id"))

    @classmethod
    def by_name(cls, name: str) -> Self:
        """Creates a SlotRef targeting a user-supplied slot name."""
        return cls(name=name)


class RotationPrerequisiteFailure(StrEnum):
    """Reasons a user does not yet meet the prerequisites to join a rotation roster."""

    MISSING_TIMEZONE = "missing_timezone"
    MISSING_CHARACTER = "missing_character"
    AVAILABILITY_PAUSED = "availability_paused"
    MISSING_AVAILABILITY = "missing_availability"


@dataclass(frozen=True, slots=True)
class RotationPrerequisiteCheck:
    """Result of evaluating all three roster prerequisites for a single user."""

    user_id: int
    timezone: str | None = None
    active_character_name: str | None = None
    missing: tuple[RotationPrerequisiteFailure, ...] = ()

    @property
    def is_eligible(self) -> bool:
        """Returns True when all rotation prerequisites are satisfied."""
        return not self.missing


@dataclass(frozen=True, slots=True)
class IneligibleRotationMember:
    """A target user skipped during batch roster add because prerequisites are incomplete."""

    user_id: int
    missing_prerequisites: tuple[RotationPrerequisiteFailure, ...]


_ROTATION_INPUT_CONFIG: Final[ConfigDict] = ConfigDict(
    strict=True,
    arbitrary_types_allowed=True,
    extra="forbid",
    frozen=True,
)


class CreateRotationInput(BaseModel):
    """Pydantic-validated payload for creating a new channel-bound rotation."""

    model_config = _ROTATION_INPUT_CONFIG

    name: PartyName
    alias: PartyAlias
    access: PartyAccessField = PartyAccess.PUBLIC
    description: PartyDescription = None


class EditRotationInput(BaseModel):
    """Pydantic-validated partial update payload for editing rotation metadata (omitted fields stay UNSET)."""

    model_config = _ROTATION_INPUT_CONFIG

    name: UnsetOrPartyName = UNSET
    alias: UnsetOrPartyAlias = UNSET
    access: UnsetOrPartyAccess = UNSET
    description: UnsetOrPartyDescription = UNSET


@dataclass(frozen=True, slots=True)
class CreateRotationResult:
    """Outcome of creating a new channel-bound rotation."""

    rotation: Rotation
    role_warnings: tuple[PartyRoleWarningCode, ...] = ()


@dataclass(frozen=True, slots=True)
class RotationEditContext:
    """Validated pre-modal snapshot for editing a rotation."""

    rotation: Rotation


@dataclass(frozen=True, slots=True)
class EditRotationResult:
    """Outcome of editing rotation metadata."""

    previous: Rotation
    rotation: Rotation
    role_warnings: tuple[PartyRoleWarningCode, ...] = ()


@dataclass(frozen=True, slots=True)
class UpdateRotationChannelResult:
    """Outcome of moving a rotation's bound channel."""

    rotation: Rotation
    previous_channel_id: int
    changed: bool


@dataclass(frozen=True, slots=True)
class RotationDeleteContext:
    """Validated confirmation prompt context prior to deleting a rotation."""

    rotation: Rotation


@dataclass(frozen=True, slots=True)
class DeleteRotationResult:
    """Outcome of deleting a rotation record and its Discord role."""

    rotation: Rotation
    role_warnings: tuple[PartyRoleWarningCode, ...] = ()


@dataclass(frozen=True, slots=True)
class RotationListViewData:
    """Loaded server rotation list page."""

    page: RotationListPage


@dataclass(frozen=True, slots=True)
class RotationInfoCardData:
    """Loaded rotation summary card data and resolved leader display names."""

    summary: RotationSummary
    display_names: dict[str, str]


@dataclass(frozen=True, slots=True)
class RotationRosterMemberEntry:
    """Enriched roster member row for `RotationInfoView` roster pagination."""

    member: PartyMember
    display_name: str
    is_leader: bool
    character_name: str | None = None
    character_level: int | None = None
    classicrank_character: ClassicRankCharacter | None = None

    @property
    def character_job(self) -> str | None:
        """Returns the cached ClassicRank job, or None when uncached or unset."""
        return self.classicrank_character.job if self.classicrank_character is not None else None


@dataclass(frozen=True, slots=True)
class RotationMembersViewData:
    """Loaded rotation summary, paginated roster entries, and resolved display names."""

    summary: RotationSummary
    page: RotationMembersPage
    entries: tuple[RotationRosterMemberEntry, ...]
    display_names: dict[str, str]


@dataclass(frozen=True, slots=True)
class JoinRotationResult:
    """Outcome of a player joining a rotation roster."""

    rotation: Rotation
    member: PartyMember
    active_character_name: str
    role_warnings: tuple[PartyRoleWarningCode, ...] = ()


@dataclass(frozen=True, slots=True)
class LeaveRotationResult:
    """Outcome of a player leaving a rotation roster and cleaning up related rotation state."""

    rotation: Rotation
    priorities_deleted: int = 0
    cleared_seed_slot_ids: tuple[UUID, ...] = ()
    vacated_shifts: tuple[VacatedRotationShift, ...] = ()
    role_warnings: tuple[PartyRoleWarningCode, ...] = ()


@dataclass(frozen=True, slots=True)
class AddRotationMembersOutcome:
    """Outcome of a leader or admin adding one or more eligible members to a rotation roster."""

    rotation: Rotation
    added_user_ids: tuple[int, ...]
    already_member_user_ids: tuple[int, ...] = ()
    ineligible_members: tuple[IneligibleRotationMember, ...] = ()
    active_character_names: dict[int, str] = field(default_factory=dict)
    role_warnings: tuple[PartyRoleWarningCode, ...] = ()


@dataclass(frozen=True, slots=True)
class RemoveRotationMemberOutcome:
    """Outcome of a leader or admin removing a member from a rotation roster."""

    rotation: Rotation
    removed_user_id: int
    self_removed: bool
    priorities_deleted: int = 0
    cleared_seed_slot_ids: tuple[UUID, ...] = ()
    vacated_shifts: tuple[VacatedRotationShift, ...] = ()
    role_warnings: tuple[PartyRoleWarningCode, ...] = ()


@dataclass(frozen=True, slots=True)
class PromoteRotationLeadersOutcome:
    """Outcome of promoting one or more guild members to rotation leader."""

    rotation: Rotation
    promoted_user_ids: tuple[int, ...]
    skipped_leader_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class DemoteRotationLeadersOutcome:
    """Outcome of removing rotation leader status from one or more users."""

    rotation: Rotation
    demoted_user_ids: tuple[int, ...]
    skipped_non_leader_ids: tuple[int, ...] = ()
    became_leaderless: bool = False


@dataclass(frozen=True, slots=True)
class TeamDeleteContext:
    """Validated confirmation prompt context prior to deleting a rotation team."""

    rotation: Rotation
    team: RotationTeam
    slot_count: int


@dataclass(frozen=True, slots=True)
class SlotDeleteContext:
    """Validated confirmation prompt context prior to deleting a rotation slot."""

    rotation: Rotation
    team: RotationTeam
    slot: RotationSlot
    priority_count: int


@dataclass(frozen=True, slots=True)
class CreateRotationTeamOutcome:
    """Outcome of adding a new team to a rotation."""

    rotation: Rotation
    team: RotationTeam


@dataclass(frozen=True, slots=True)
class RenameRotationTeamOutcome:
    """Outcome of renaming an existing rotation team."""

    rotation: Rotation
    team: RotationTeam
    previous_name: str
    changed: bool = True


@dataclass(frozen=True, slots=True)
class DeleteRotationTeamOutcome:
    """Outcome of deleting a rotation team and its cascading slots."""

    rotation: Rotation
    deleted_team: RotationTeam
    deleted_slot_count: int


@dataclass(frozen=True, slots=True)
class CreateRotationSlotOutcome:
    """Outcome of adding a new slot to a rotation team."""

    rotation: Rotation
    team: RotationTeam
    slot: RotationSlot


@dataclass(frozen=True, slots=True)
class RenameRotationSlotOutcome:
    """Outcome of renaming an existing rotation slot."""

    rotation: Rotation
    team: RotationTeam
    slot: RotationSlot
    previous_name: str
    changed: bool = True


@dataclass(frozen=True, slots=True)
class DeleteRotationSlotOutcome:
    """Outcome of deleting a rotation slot."""

    rotation: Rotation
    team: RotationTeam
    deleted_slot: RotationSlot
    deleted_priority_count: int = 0


@dataclass(frozen=True, slots=True)
class SlotPriorityEditorData:
    """Loaded slot priority editor state and resolved display names."""

    rotation: Rotation
    team: RotationTeam
    slot: RotationSlot
    priority_user_ids: tuple[int, ...]
    display_names: dict[str, str]


@dataclass(frozen=True, slots=True)
class UpdateSlotPrioritiesOutcome:
    """Outcome of replacing a slot's priority member list."""

    rotation: Rotation
    team: RotationTeam
    slot: RotationSlot
    priority_user_ids: tuple[int, ...]
    previous_priority_user_ids: tuple[int, ...]
    display_names: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RotationTeamInspectorData:
    """Loaded rotation summary and single-team slots for `RotationInfoView` team inspector mode."""

    summary: RotationSummary
    team: RotationTeamSummary
    slots: tuple[RotationSlotSummary, ...]
    display_names: dict[str, str]


@dataclass(frozen=True, slots=True)
class TeamAutocompleteCandidate:
    """Autocomplete candidate representing a team in the bound channel's rotation."""

    team_id: UUID
    name: str
    sort_order: int


@dataclass(frozen=True, slots=True)
class SlotAutocompleteResult:
    """Autocomplete candidates for slots in the bound channel's rotation."""

    is_multi_team: bool
    entries: tuple[RotationSlotAutocompleteEntry, ...]


@dataclass(frozen=True, slots=True)
class SkippedSeedWarning:
    """Non-blocking warning describing a pre-start slot seed that could not be materialized."""

    team_name: str
    slot_name: str
    user_id: int
    reason: SkippedSeedReason
    missing_prerequisites: tuple[RotationPrerequisiteFailure, ...] = ()


@dataclass(frozen=True, slots=True)
class InitialSlotAssignment:
    """Summary of one slot's initial assignment (active T-0, imminent `< 10m`, or `OPEN`) on start."""

    team_id: UUID
    team_name: str
    team_sort_order: int
    slot_id: UUID
    slot_name: str
    slot_sort_order: int
    user_id: int | None = None
    start_utc: datetime | None = None
    end_utc: datetime | None = None
    is_imminent: bool = False
    was_seeded: bool = False


@dataclass(frozen=True, slots=True)
class RecomputeRotationScheduleResult:
    """Outcome of running unlocked schedule recomputation for a running rotation."""

    rotation: Rotation
    horizon_end_utc: datetime
    deleted_count: int
    updated_count: int
    inserted_count: int
    horizon_extended: bool = False

    @property
    def has_changes(self) -> bool:
        """Returns True when recomputation modified any shifts or advanced the schedule horizon."""
        return bool(self.deleted_count or self.updated_count or self.inserted_count or self.horizon_extended)


@dataclass(frozen=True, slots=True)
class StartRotationOutcome:
    """Outcome of starting a rotation, consuming seeds, and materializing its initial 24-hour horizon."""

    rotation: Rotation
    started_at: datetime
    horizon_end_utc: datetime
    initial_assignments: tuple[InitialSlotAssignment, ...]
    mention_user_ids: tuple[int, ...]
    skipped_seeds: tuple[SkippedSeedWarning, ...] = ()
    display_names: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class StopRotationOutcome:
    """Outcome of stopping a running rotation and cleaning up active/upcoming schedule state."""

    rotation: Rotation
    stopped_at: datetime
    truncated_shift_count: int
    deleted_future_shift_count: int
    cancelled_fill_request_count: int
    deleted_opt_out_count: int
    previous_sticky_message_id: int | None = None


@dataclass(frozen=True, slots=True)
class AutoStopRotationOutcome:
    """Outcome of an idempotent unreachable/deleted-channel auto-stop attempt."""

    stopped: bool
    rotation_id: UUID
    alias: str | None = None
    channel_id: int | None = None


@dataclass(frozen=True, slots=True)
class OverlapConflictContext:
    """Structured details of an existing shift that blocks a manual slot override."""

    conflict_alias: str
    conflict_team_name: str
    conflict_slot_name: str
    conflict_start_utc: datetime
    conflict_end_utc: datetime
    is_same_rotation: bool

    def __post_init__(self) -> None:
        start_utc = ensure_utc_datetime(self.conflict_start_utc)
        end_utc = ensure_utc_datetime(self.conflict_end_utc)
        if end_utc <= start_utc:
            raise ValueError("conflict_end_utc must be after conflict_start_utc")
        # Frozen dataclasses block normal assignment, so write normalized UTC timestamps via object.__setattr__.
        object.__setattr__(self, "conflict_start_utc", start_utc)
        object.__setattr__(self, "conflict_end_utc", end_utc)


@dataclass(frozen=True, slots=True)
class DisplacedShiftSummary:
    """Summary of an upcoming or active shift overwritten during a manual slot override."""

    team_name: str
    slot_name: str
    user_id: int
    start_utc: datetime
    end_utc: datetime

    def __post_init__(self) -> None:
        validate_positive_snowflake(value=self.user_id, field_name="user_id")
        start_utc = ensure_utc_datetime(self.start_utc)
        end_utc = ensure_utc_datetime(self.end_utc)
        if end_utc <= start_utc:
            raise ValueError("end_utc must be after start_utc")
        # Frozen dataclasses block normal assignment, so write normalized UTC timestamps via object.__setattr__.
        object.__setattr__(self, "start_utc", start_utc)
        object.__setattr__(self, "end_utc", end_utc)


@dataclass(frozen=True, slots=True)
class AssignRotationSlotOutcome:
    """Outcome of pre-seeding a stopped slot or manually assigning a running slot."""

    mode: Literal["seeded", "assigned"]
    rotation: Rotation
    team: RotationTeam
    slot: RotationSlot
    target_user_id: int
    seeded_duration_seconds: int | None = None
    previous_seeded_user_id: int | None = None
    start_utc: datetime | None = None
    end_utc: datetime | None = None
    should_ping_target: bool = False
    displaced_shifts: tuple[DisplacedShiftSummary, ...] = ()
    superseded_checkin_message_ids: tuple[int, ...] = ()
    cancelled_fill_prompt_message_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class UnassignRotationSlotOutcome:
    """Outcome of clearing a stopped slot seed or vacating a running slot shift chain."""

    mode: Literal["seed_cleared", "unassigned"]
    rotation: Rotation
    team: RotationTeam
    slot: RotationSlot
    cleared_seed: bool = False
    previous_seeded_user_id: int | None = None
    removed_user_id: int | None = None
    vacated_start_utc: datetime | None = None
    vacated_end_utc: datetime | None = None
    superseded_checkin_message_ids: tuple[int, ...] = ()
    cancelled_fill_prompt_message_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class SwapRotationSlotsOutcome:
    """Outcome of immediately swapping active shift holders between two slots."""

    rotation: Rotation
    team_a: RotationTeam
    slot_a: RotationSlot
    team_b: RotationTeam
    slot_b: RotationSlot
    swapped_at: datetime
    moved_from_a_user_id: int | None
    moved_from_a_end_utc: datetime | None
    moved_from_b_user_id: int | None
    moved_from_b_end_utc: datetime | None
    mention_user_ids: tuple[int, ...]
    displaced_shifts: tuple[DisplacedShiftSummary, ...] = ()
    superseded_checkin_message_ids: tuple[int, ...] = ()
    cancelled_fill_prompt_message_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class VacatedGapEvent:
    """Structured metadata for an immediate (< 15m) gap vacated during hook or departure reconciliation."""

    server_id: int
    rotation_id: UUID
    slot_id: UUID
    user_id: int
    vacated_start_utc: datetime
    vacated_end_utc: datetime
    was_active: bool
    reason: VacatedGapReason
    checkin_message_id: int | None = None


@dataclass(frozen=True, slots=True)
class RotationHookReconcileSummary:
    """Outcome of a user-update, server-config, or member-departure reconciliation pass."""

    recomputed_rotation_ids: tuple[UUID, ...] = ()
    changed_rotation_ids: tuple[UUID, ...] = ()
    vacated_gaps: tuple[VacatedGapEvent, ...] = ()


@dataclass(frozen=True, slots=True)
class OfflineDepartureReconcileSummary:
    """Outcome of startup offline-departure reconciliation across chunked bot guilds."""

    guilds_checked: int = 0
    departed_users_cleaned: int = 0
    rotations_updated: int = 0
    vacated_gaps: tuple[VacatedGapEvent, ...] = ()
