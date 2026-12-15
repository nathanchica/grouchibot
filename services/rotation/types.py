from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from data.classicrank.types import ClassicRankCharacter
from data.common.types import UNSET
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
from data.rotation.models import Rotation
from data.rotation.types import (
    RotationListPage,
    RotationMembersPage,
    RotationSummary,
    VacatedRotationShift,
)
from services.context import GuildContext
from services.party.types import DEFAULT_PARTY_LOCKS, PartyRoleWarningCode
from utils.lock import KeyedAsyncLock

type RotationId = UUID


def normalize_rotation_id(value: object) -> RotationId:
    """Normalizes a rotation identifier into a `UUID`."""
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        try:
            return UUID(stripped)
        except ValueError:
            pass
    raise ValueError(f"rotation_id must be a valid UUID, got {value!r}")


# Per-server lock keyed by guild_id so cross-rotation exclusivity and mutations serialize safely.
DEFAULT_ROTATION_LOCKS: Final[KeyedAsyncLock[int]] = KeyedAsyncLock()

RotationAutocompleteScope = Literal["all", "admin"]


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
        if self.channel_id is not None and (
            isinstance(self.channel_id, bool) or not isinstance(self.channel_id, int) or self.channel_id <= 0
        ):
            raise ValueError("channel_id must be a positive integer")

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
