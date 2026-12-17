from enum import StrEnum
from typing import Final

ROTATION_TEAM_NAME_MAX_LENGTH: Final[int] = 50
ROTATION_SLOT_NAME_MAX_LENGTH: Final[int] = 30
ROTATION_DEFAULT_TEAM_NAME: Final[str] = "Team 1"
ROTATION_MEMBERS_PAGE_SIZE: Final[int] = 15
DEFAULT_ROTATION_PAGE_SIZE: Final[int] = 25
DEFAULT_ROTATION_MEMBERS_PAGE_SIZE: Final[int] = ROTATION_MEMBERS_PAGE_SIZE

MAX_ROTATION_TEAMS: Final[int] = 25
MAX_TEAM_SLOTS: Final[int] = 25
MAX_SLOT_PRIORITIES: Final[int] = 25
MAX_STICKY_CLAIMABLE_GAPS: Final[int] = 25

SHIFT_STEP_MINUTES: Final[int] = 30
SHIFT_STEP_SECONDS: Final[int] = SHIFT_STEP_MINUTES * 60
ROTATION_CHECKIN_LEAD_MINUTES: Final[int] = 15
MAX_SHIFT_DURATION_HOURS: Final[int] = 18
MAX_SHIFT_DURATION_SECONDS: Final[int] = MAX_SHIFT_DURATION_HOURS * 60 * 60
ROTATION_CHECKIN_GRACE_MINUTES: Final[int] = 5
ROTATION_NOSHOW_AUTOVACATE_MINUTES: Final[int] = 15
ROTATION_HORIZON_REPLENISH_THRESHOLD_HOURS: Final[int] = 18
ROTATION_SHIFT_RETENTION_DAYS: Final[int] = 7
ROTATION_TERMINAL_FILL_RETENTION_HOURS: Final[int] = 24


class RotationStatus(StrEnum):
    """Lifecycle states for a channel-bound rotation."""

    STOPPED = "stopped"
    RUNNING = "running"


class RotationShiftSource(StrEnum):
    """How a rotation shift assignment was created."""

    AUTO = "auto"
    MANUAL = "manual"
    FILL = "fill"


class RotationCheckinStatus(StrEnum):
    """Handover check-in and cover-waiting states for a scheduled shift."""

    NOT_REQUIRED = "not_required"
    PENDING = "pending"
    PINGED = "pinged"
    CONFIRMED = "confirmed"
    SEEKING_FILL = "seeking_fill"


class RotationFillReason(StrEnum):
    """Why an active fill request was opened for a rotation slot gap."""

    COVER_REQUESTED = "cover_requested"
    CHECKIN_UNCONFIRMED = "checkin_unconfirmed"
    CHECKIN_DECLINED = "checkin_declined"
    SLOT_VACATED = "slot_vacated"


class RotationFillStatus(StrEnum):
    """Lifecycle states for a shift fill request."""

    ACTIVE = "active"
    FILLED = "filled"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class RotationOptOutReason(StrEnum):
    """Reasons a player is excluded from automatic assignment for a time window."""

    COVER_REQUESTED = "cover_requested"
    CHECKIN_DECLINED = "checkin_declined"
    CHECKIN_UNCONFIRMED = "checkin_unconfirmed"
    SLOT_UNASSIGNED = "slot_unassigned"
    SHIFT_DROPPED = "shift_dropped"
