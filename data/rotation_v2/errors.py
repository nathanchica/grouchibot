"""Self-contained exception hierarchy for the rotation v2 data layer."""

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from data.rotation_v2._invariants import validate_enum_member
from data.rotation_v2.constants import RotationStatus


class RotationExclusivityConflictKind(StrEnum):
    """Exclusivity scope violated by a rotation block or playtime session."""

    SLOT = "slot"
    SERVER_USER = "server_user"


class RotationFillConflictKind(StrEnum):
    """Conflict scope violated by an active fill or cover request."""

    SLOT_GAP = "slot_gap"
    ACTIVE_HOLDER = "active_holder"


class RotationLastSlotTargetKind(StrEnum):
    """Target entity protected by the running rotation's last-slot guard."""

    TEAM = "team"
    SLOT = "slot"


class RotationV2DataError(Exception):
    """Base class for all rotation v2 data-layer exceptions."""


class RotationNotFoundError(RotationV2DataError):
    """Raised when a requested rotation record does not exist."""

    def __init__(
        self,
        *,
        rotation_id: UUID | None = None,
        alias: str | None = None,
        channel_id: int | None = None,
    ) -> None:
        self.rotation_id = rotation_id
        self.alias = alias
        self.channel_id = channel_id
        if rotation_id is not None:
            message = f"Rotation '{rotation_id}' was not found"
        elif alias is not None:
            message = f"Rotation with alias '{alias}' was not found"
        elif channel_id is not None:
            message = f"Rotation bound to channel '{channel_id}' was not found"
        else:
            message = "Rotation was not found"
        super().__init__(message)


class RotationTeamNotFoundError(RotationV2DataError):
    """Raised when a requested rotation team does not exist in the rotation."""

    def __init__(self, *, team_id: UUID, rotation_id: UUID | None = None) -> None:
        self.team_id = team_id
        self.rotation_id = rotation_id
        super().__init__(f"Rotation team '{team_id}' was not found")


class RotationSlotNotFoundError(RotationV2DataError):
    """Raised when a requested rotation slot does not exist in the rotation."""

    def __init__(self, *, slot_id: UUID, rotation_id: UUID | None = None) -> None:
        self.slot_id = slot_id
        self.rotation_id = rotation_id
        super().__init__(f"Rotation slot '{slot_id}' was not found")


class RotationCheckinNotFoundError(RotationV2DataError):
    """Raised when a requested rotation check-in record does not exist."""

    def __init__(self, *, checkin_id: UUID) -> None:
        self.checkin_id = checkin_id
        super().__init__(f"Rotation check-in '{checkin_id}' was not found")


class RotationFillRequestNotFoundError(RotationV2DataError):
    """Raised when a requested rotation fill request record does not exist."""

    def __init__(self, *, fill_request_id: UUID) -> None:
        self.fill_request_id = fill_request_id
        super().__init__(f"Rotation fill request '{fill_request_id}' was not found")


class RotationPlaytimeSessionNotFoundError(RotationV2DataError):
    """Raised when a requested rotation playtime session record does not exist."""

    def __init__(self, *, session_id: UUID) -> None:
        self.session_id = session_id
        super().__init__(f"Rotation playtime session '{session_id}' was not found")


class RotationAliasAlreadyExistsError(RotationV2DataError):
    """Raised when an alias is already used by another rotation within the same server."""

    def __init__(self, *, server_id: int, alias: str) -> None:
        self.server_id = server_id
        self.alias = alias
        super().__init__(f"Rotation alias '{alias}' is already used in server '{server_id}'")


class RotationChannelAlreadyBoundError(RotationV2DataError):
    """Raised when a Discord channel or thread is already bound to another rotation."""

    def __init__(
        self,
        *,
        server_id: int,
        channel_id: int,
        owner_alias: str | None = None,
    ) -> None:
        self.server_id = server_id
        self.channel_id = channel_id
        self.owner_alias = owner_alias
        if owner_alias is not None:
            message = f"Channel '{channel_id}' is already bound to rotation '{owner_alias}'"
        else:
            message = f"Channel '{channel_id}' is already bound to another rotation"
        super().__init__(message)


class RotationRoleAlreadyAssignedError(RotationV2DataError):
    """Raised when a Discord role ID is already assigned to another rotation in the server."""

    def __init__(self, *, server_id: int, role_id: int) -> None:
        self.server_id = server_id
        self.role_id = role_id
        super().__init__(f"Role '{role_id}' is already assigned to another rotation in server '{server_id}'")


class RotationTeamNameAlreadyExistsError(RotationV2DataError):
    """Raised when a team name collides case-insensitively inside the same rotation."""

    def __init__(self, *, rotation_id: UUID, name: str) -> None:
        self.rotation_id = rotation_id
        self.name = name
        super().__init__(f"Team name '{name}' already exists in rotation '{rotation_id}'")


class RotationSlotNameAlreadyExistsError(RotationV2DataError):
    """Raised when a slot name collides case-insensitively inside the same team."""

    def __init__(self, *, team_id: UUID, name: str) -> None:
        self.team_id = team_id
        self.name = name
        super().__init__(f"Slot name '{name}' already exists in team '{team_id}'")


class RotationBlockConflictError(RotationV2DataError):
    """Raised when assigning a 30-minute block violates slot or server-wide user exclusivity."""

    def __init__(
        self,
        *,
        block_start_utc: datetime,
        conflict_kind: RotationExclusivityConflictKind,
        user_id: int | None = None,
        slot_id: UUID | None = None,
        conflict_rotation_id: UUID | None = None,
        constraint_name: str | None = None,
    ) -> None:
        validate_enum_member(
            value=conflict_kind,
            enum_cls=RotationExclusivityConflictKind,
            field_name="conflict_kind",
        )
        self.block_start_utc = block_start_utc
        self.conflict_kind = conflict_kind
        self.user_id = user_id
        self.slot_id = slot_id
        self.conflict_rotation_id = conflict_rotation_id
        self.constraint_name = constraint_name
        super().__init__(f"Block conflict ({conflict_kind.value}) at {block_start_utc.isoformat()}")


class RotationSlotSeedConflictError(RotationV2DataError):
    """Raised when pre-seeding a slot with a player already seeded on another slot."""

    def __init__(
        self,
        *,
        user_id: int,
        existing_slot_id: UUID,
        existing_slot_name: str | None = None,
        existing_team_name: str | None = None,
    ) -> None:
        self.user_id = user_id
        self.existing_slot_id = existing_slot_id
        self.existing_slot_name = existing_slot_name
        self.existing_team_name = existing_team_name
        super().__init__(f"User '{user_id}' is already seeded on slot '{existing_slot_id}'")


class RotationCheckinConflictError(RotationV2DataError):
    """Raised when inserting a duplicate active check-in for the same slot shift start."""

    def __init__(self, *, slot_id: UUID, shift_start_utc: datetime) -> None:
        self.slot_id = slot_id
        self.shift_start_utc = shift_start_utc
        super().__init__(f"Active check-in already exists for slot '{slot_id}' at {shift_start_utc.isoformat()}")


class RotationFillRequestConflictError(RotationV2DataError):
    """Raised when creating an overlapping active fill or cover request on the same slot."""

    def __init__(
        self,
        *,
        slot_id: UUID,
        gap_start_utc: datetime | None = None,
        conflict_kind: RotationFillConflictKind = RotationFillConflictKind.SLOT_GAP,
    ) -> None:
        validate_enum_member(
            value=conflict_kind,
            enum_cls=RotationFillConflictKind,
            field_name="conflict_kind",
        )
        self.slot_id = slot_id
        self.gap_start_utc = gap_start_utc
        self.conflict_kind = conflict_kind
        super().__init__(f"Active fill request conflict ({conflict_kind.value}) on slot '{slot_id}'")


class RotationPlaytimeSessionConflictError(RotationV2DataError):
    """Raised when opening a playtime session while the slot or user already has one active."""

    def __init__(
        self,
        *,
        conflict_kind: RotationExclusivityConflictKind,
        slot_id: UUID | None = None,
        user_id: int | None = None,
    ) -> None:
        validate_enum_member(
            value=conflict_kind,
            enum_cls=RotationExclusivityConflictKind,
            field_name="conflict_kind",
        )
        self.conflict_kind = conflict_kind
        self.slot_id = slot_id
        self.user_id = user_id
        super().__init__(f"Active playtime session already exists ({conflict_kind.value})")


class RotationMemberCapacityError(RotationV2DataError):
    """Raised when adding members would exceed the rotation roster limit."""

    def __init__(
        self,
        *,
        max_members: int,
        current_count: int | None = None,
        requested_count: int | None = None,
    ) -> None:
        self.max_members = max_members
        self.current_count = current_count
        self.requested_count = requested_count
        super().__init__(f"Rotation cannot exceed {max_members} roster members")


class RotationLeaderCapacityError(RotationV2DataError):
    """Raised when adding leaders would exceed the rotation leader limit."""

    def __init__(
        self,
        *,
        max_leaders: int,
        current_count: int | None = None,
        requested_count: int | None = None,
    ) -> None:
        self.max_leaders = max_leaders
        self.current_count = current_count
        self.requested_count = requested_count
        super().__init__(f"Rotation cannot exceed {max_leaders} leaders")


class RotationTeamCapacityError(RotationV2DataError):
    """Raised when adding a team would exceed the maximum teams per rotation."""

    def __init__(self, *, max_teams: int, current_count: int | None = None) -> None:
        self.max_teams = max_teams
        self.current_count = current_count
        super().__init__(f"Rotation cannot exceed {max_teams} teams")


class RotationSlotCapacityError(RotationV2DataError):
    """Raised when adding a slot would exceed the maximum slots per team."""

    def __init__(
        self,
        *,
        max_slots: int,
        current_count: int | None = None,
        team_name: str | None = None,
    ) -> None:
        self.max_slots = max_slots
        self.current_count = current_count
        self.team_name = team_name
        super().__init__(f"Team cannot exceed {max_slots} slots")


class RotationSlotPriorityCapacityError(RotationV2DataError):
    """Raised when a slot priority pool exceeds the maximum allowed members."""

    def __init__(self, *, max_priorities: int, requested_count: int | None = None) -> None:
        self.max_priorities = max_priorities
        self.requested_count = requested_count
        super().__init__(f"Slot priority pool cannot exceed {max_priorities} members")


class RotationPriorityNonMemberError(RotationV2DataError):
    """Raised when requested priority users do not belong to the rotation roster."""

    def __init__(self, *, non_member_user_ids: tuple[int, ...]) -> None:
        self.non_member_user_ids = tuple(non_member_user_ids)
        super().__init__("All slot priority members must belong to the rotation roster")


class RotationStatusConflictError(RotationV2DataError):
    """Raised when a lifecycle operation finds the rotation in the wrong status."""

    def __init__(self, *, current_status: RotationStatus, expected_status: RotationStatus) -> None:
        validate_enum_member(value=current_status, enum_cls=RotationStatus, field_name="current_status")
        validate_enum_member(value=expected_status, enum_cls=RotationStatus, field_name="expected_status")
        self.current_status = current_status
        self.expected_status = expected_status
        super().__init__(f"Rotation is '{current_status.value}', expected '{expected_status.value}'")


class RotationNoSlotsError(RotationV2DataError):
    """Raised when attempting to start a rotation that has zero configured slots."""

    def __init__(self, *, rotation_id: UUID | None = None) -> None:
        self.rotation_id = rotation_id
        super().__init__("Rotation must have at least one configured slot before starting")


class RotationLastSlotGuardError(RotationV2DataError):
    """Raised when deleting the last slot or last slotted team of a running rotation."""

    def __init__(self, *, target_kind: RotationLastSlotTargetKind) -> None:
        validate_enum_member(
            value=target_kind,
            enum_cls=RotationLastSlotTargetKind,
            field_name="target_kind",
        )
        self.target_kind = target_kind
        label = "last slotted team" if target_kind is RotationLastSlotTargetKind.TEAM else "last remaining slot"
        super().__init__(f"Cannot remove the {label} while the rotation is running")


class RotationInvalidBlockTransitionError(RotationV2DataError):
    """Raised when attempting an illegal block state or source transition."""

    def __init__(self, *, message: str) -> None:
        super().__init__(message)
