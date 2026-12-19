from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Literal, Self
from uuid import UUID

import discord
from pydantic import ValidationInfo, field_validator

from data.classicrank.types import ClassicRankCharacter
from data.common.validators import ensure_utc_datetime
from data.party.constants import PartyAccess, PartyMembershipType
from data.party.models import Party, PartyMember
from data.party.types import PartyListPage, PartyMembersPage, PartySummary
from data.party.validators import (
    PartyAccessField,
    PartyAlias,
    PartyBio,
    PartyCategoryField,
    PartyDescription,
    PartyMembershipTypeField,
    PartyName,
    UnsetOrPartyAccess,
    UnsetOrPartyAlias,
    UnsetOrPartyBio,
    UnsetOrPartyCategory,
    UnsetOrPartyDescription,
    UnsetOrPartyName,
    coerce_party_temp_duration,
)
from services.availability.types import AVAILABILITY_FIND_LOOKAHEAD_DAYS, require_positive_int
from services.common import ServiceInputModel
from services.context import GuildContext
from utils.lock import KeyedAsyncLock
from utils.types import UNSET

type PartyId = UUID


def normalize_party_id(value: object) -> PartyId:
    """Normalizes a party identifier into a `UUID`."""
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        try:
            return UUID(stripped)
        except ValueError:
            pass
    raise ValueError(f"party_id must be a valid UUID, got {value!r}")


PartyCommandScope = Literal["all", "member", "leader_or_admin"]

PartyRoleWarningCode = Literal[
    "role_create_missing_permissions",
    "role_create_failed",
    "divider_role_missing",
    "divider_role_above_bot",
    "role_position_failed",
    "role_assign_missing_permissions",
    "role_assign_failed",
    "role_unassign_missing_permissions",
    "role_unassign_failed",
    "expired_role_unassign_missing_permissions",
    "expired_role_unassign_failed",
    "role_rename_missing_permissions",
    "role_rename_failed",
    "role_delete_missing_permissions",
    "role_delete_failed",
    "role_missing",
]

DEFAULT_PARTY_LOCKS: Final[KeyedAsyncLock[tuple[int, str]]] = KeyedAsyncLock()
PARTY_AVAILABILITY_PAGE_SIZE: Final[int] = 10

# Only standard text channels and threads can be attached to a party.
ALLOWED_PARTY_CHANNEL_TYPES: Final[tuple[discord.ChannelType, ...]] = (
    discord.ChannelType.text,
    discord.ChannelType.public_thread,
    discord.ChannelType.private_thread,
)


@dataclass(frozen=True, slots=True)
class PartyActionContext(GuildContext):
    """GuildContext extended with per-party concurrency locks."""

    locks: KeyedAsyncLock[tuple[int, str]] = DEFAULT_PARTY_LOCKS


@dataclass(frozen=True, slots=True)
class PartyRef:
    """Unambiguous party lookup target: either immutable `party_id` or user-supplied `alias`."""

    party_id: PartyId | None = None
    alias: str | None = None

    def __post_init__(self) -> None:
        if (self.party_id is None) == (self.alias is None):
            raise ValueError("Exactly one of party_id or alias must be provided")
        if self.party_id is not None and not isinstance(self.party_id, UUID):
            object.__setattr__(self, "party_id", normalize_party_id(self.party_id))

    @classmethod
    def by_id(cls, party_id: PartyId | str) -> Self:
        """Creates a PartyRef targeting an immutable party ID."""
        return cls(party_id=normalize_party_id(party_id))

    @classmethod
    def by_alias(cls, alias: str) -> Self:
        """Creates a PartyRef targeting a user-supplied party alias (validated in service actions)."""
        return cls(alias=alias)


class CreatePartyInput(ServiceInputModel):
    """Pydantic-validated payload for creating a new party."""

    name: PartyName
    alias: PartyAlias
    category: PartyCategoryField
    access: PartyAccessField = PartyAccess.PUBLIC
    description: PartyDescription = None
    creator_bio: PartyBio = None


class EditPartyInput(ServiceInputModel):
    """Pydantic-validated partial update payload for editing party metadata (omitted fields stay UNSET)."""

    name: UnsetOrPartyName = UNSET
    alias: UnsetOrPartyAlias = UNSET
    category: UnsetOrPartyCategory = UNSET
    access: UnsetOrPartyAccess = UNSET
    description: UnsetOrPartyDescription = UNSET


class _PartyMembershipInputBase(ServiceInputModel):
    """Shared Pydantic fields and temporary-duration validation for party join/add payloads."""

    membership_type: PartyMembershipTypeField = PartyMembershipType.PERMANENT
    raw_duration: str | None = None

    @field_validator("raw_duration", mode="after")
    @classmethod
    def _validate_duration_when_temporary(cls, value: str | None, info: ValidationInfo) -> str | None:
        # Validate in a field validator so duration errors are collected alongside sibling field errors.
        if info.data.get("membership_type") == PartyMembershipType.TEMPORARY:
            coerce_party_temp_duration(value)
        return value

    @property
    def duration(self) -> timedelta | None:
        """Returns the parsed temporary duration, or None for permanent membership."""
        if self.membership_type != PartyMembershipType.TEMPORARY:
            return None
        return coerce_party_temp_duration(self.raw_duration)


class JoinPartyInput(_PartyMembershipInputBase):
    """Pydantic-validated payload for joining a party as a permanent or temporary member."""

    bio: PartyBio = None


DEFAULT_JOIN_PARTY_INPUT: Final[JoinPartyInput] = JoinPartyInput()


class AddPartyMembersInput(_PartyMembershipInputBase):
    """Pydantic-validated payload for adding one or more members as permanent or temporary members."""


DEFAULT_ADD_PARTY_MEMBERS_INPUT: Final[AddPartyMembersInput] = AddPartyMembersInput()


class UpdatePartySelfInput(ServiceInputModel):
    """Pydantic-validated payload for updating caller's bio and/or upgrading membership to permanent."""

    bio: UnsetOrPartyBio = UNSET
    upgrade_to_permanent: bool = False


@dataclass(frozen=True, slots=True)
class CreatePartyResult:
    """Outcome of creating a new server party."""

    party: Party
    role_warnings: tuple[PartyRoleWarningCode, ...] = ()


@dataclass(frozen=True, slots=True)
class PartyEditContext:
    """Validated pre-modal snapshot for editing a party."""

    party: Party


@dataclass(frozen=True, slots=True)
class EditPartyResult:
    """Outcome of editing party metadata."""

    previous: Party
    party: Party
    role_warnings: tuple[PartyRoleWarningCode, ...] = ()


@dataclass(frozen=True, slots=True)
class PartyChannelEditContext:
    """Validated party snapshot loaded before opening the channel editor."""

    party: Party
    role_warnings: tuple[PartyRoleWarningCode, ...] = ()


@dataclass(frozen=True, slots=True)
class UpdatePartyChannelResult:
    """Outcome of attaching, replacing, or clearing a party's channel."""

    party: Party
    previous_channel_id: int | None
    changed: bool
    role_warnings: tuple[PartyRoleWarningCode, ...] = ()


@dataclass(frozen=True, slots=True)
class PartyJoinContext:
    """Validated pre-modal snapshot for joining a party."""

    party: Party


@dataclass(frozen=True, slots=True)
class JoinPartyResult:
    """Outcome of joining a party as a permanent or temporary member."""

    party: Party
    member: PartyMember
    role_warnings: tuple[PartyRoleWarningCode, ...] = ()


@dataclass(frozen=True, slots=True)
class PartySelfInfoResult:
    """Active caller membership details for `@bot party <alias> self` / `/party self`."""

    party: Party
    member: PartyMember
    is_leader: bool


@dataclass(frozen=True, slots=True)
class UpdatePartySelfResult:
    """Outcome of updating caller's bio and/or upgrading `temporary` -> `permanent`."""

    party: Party
    member: PartyMember
    upgraded: bool
    bio_changed: bool
    changed: bool
    role_warnings: tuple[PartyRoleWarningCode, ...] = ()


@dataclass(frozen=True, slots=True)
class LeavePartyResult:
    """Outcome of a member leaving a party."""

    party: Party
    is_leaderless: bool
    became_empty: bool
    is_private: bool
    role_warnings: tuple[PartyRoleWarningCode, ...] = ()


@dataclass(frozen=True, slots=True)
class PartyAddContext:
    """Validated pre-modal snapshot for adding members to a party."""

    party: Party


@dataclass(frozen=True, slots=True)
class AddPartyMembersOutcome:
    """Outcome of a leader/admin adding one or more members to a party."""

    party: Party
    added_user_ids: tuple[int, ...]
    skipped_user_ids: tuple[int, ...]
    membership_type: PartyMembershipType = PartyMembershipType.PERMANENT
    expires_at: datetime | None = None
    role_warnings: tuple[PartyRoleWarningCode, ...] = ()


@dataclass(frozen=True, slots=True)
class RemovePartyMemberResult:
    """Outcome of a leader/admin removing a member from a party."""

    party: Party
    removed_user_id: int
    self_removed: bool
    is_leaderless: bool
    became_empty: bool
    is_private: bool
    role_warnings: tuple[PartyRoleWarningCode, ...] = ()


@dataclass(frozen=True, slots=True)
class MovePartyMemberOutcome:
    """Outcome of moving a guild member between parties (or adding if absent from source)."""

    from_party: Party
    to_party: Party
    target_user_id: int
    removed_from_source: bool
    added_to_destination: bool
    source_is_leaderless: bool
    source_became_empty: bool
    source_is_private: bool
    role_warnings: tuple[PartyRoleWarningCode, ...] = ()


@dataclass(frozen=True, slots=True)
class PromotePartyLeadersOutcome:
    """Outcome of promoting one or more users to party leader."""

    party: Party
    promoted_user_ids: tuple[int, ...]
    skipped_leader_ids: tuple[int, ...]
    role_warnings: tuple[PartyRoleWarningCode, ...] = ()


@dataclass(frozen=True, slots=True)
class DemotePartyLeadersOutcome:
    """Outcome of removing party leader status from one or more users."""

    party: Party
    demoted_user_ids: tuple[int, ...]
    skipped_non_leader_ids: tuple[int, ...]
    became_leaderless: bool
    role_warnings: tuple[PartyRoleWarningCode, ...] = ()


@dataclass(frozen=True, slots=True)
class PartyDeleteContext:
    """Validated confirmation prompt context prior to deleting a party."""

    party: Party


@dataclass(frozen=True, slots=True)
class DeletePartyResult:
    """Outcome of deleting a party record."""

    party: Party
    role_warnings: tuple[PartyRoleWarningCode, ...] = ()


@dataclass(frozen=True, slots=True)
class PartyListViewData:
    """Loaded server party list page."""

    page: PartyListPage


@dataclass(frozen=True, slots=True)
class PartyInfoCardData:
    """Loaded party summary card data and resolved leader display names."""

    summary: PartySummary
    display_names: dict[str, str]
    role_warnings: tuple[PartyRoleWarningCode, ...] = ()


@dataclass(frozen=True, slots=True)
class PartyMembersViewData:
    """Loaded party summary, member page, and resolved display names."""

    summary: PartySummary
    page: PartyMembersPage
    display_names: dict[str, str]
    role_warnings: tuple[PartyRoleWarningCode, ...] = ()


@dataclass(frozen=True, slots=True)
class AvailablePartyMemberEntry:
    """Enriched party member entry returned by `/party availability`."""

    user_id: int
    display_name: str
    available_until_utc: datetime
    remaining: timedelta
    extends_beyond_lookahead: bool = False
    character_name: str | None = None
    classicrank_character: ClassicRankCharacter | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "available_until_utc", ensure_utc_datetime(self.available_until_utc))
        if not isinstance(self.remaining, timedelta) or self.remaining <= timedelta(0):
            raise ValueError("remaining must be a positive timedelta")

    @property
    def character_level(self) -> int | None:
        """Returns the ClassicRank level of the member's first character, if resolved."""
        return self.classicrank_character.level if self.classicrank_character is not None else None


@dataclass(frozen=True, slots=True)
class PartyAvailabilityResult:
    """Sorted availability query results for active members of a party at `target_utc`."""

    summary: PartySummary
    target_utc: datetime
    is_now: bool
    lookahead_days: int = AVAILABILITY_FIND_LOOKAHEAD_DAYS
    entries: tuple[AvailablePartyMemberEntry, ...] = ()
    role_warnings: tuple[PartyRoleWarningCode, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "target_utc", ensure_utc_datetime(self.target_utc))
        require_positive_int(value=self.lookahead_days, name="lookahead_days")

    @property
    def total_count(self) -> int:
        """Returns the total number of matching available party members."""
        return len(self.entries)

    @property
    def is_empty(self) -> bool:
        """Returns True when no eligible party members are available at `target_utc`."""
        return not self.entries
