"""Business, scheduling, command, and UI policy constants for rotation v2."""

from datetime import timedelta
from enum import StrEnum
from typing import Final

from data.rotation_v2.constants import BLOCK_DURATION_MINUTES

ROTATION_RESERVED_ALIASES: Final[frozenset[str]] = frozenset(
    {
        "create",
        "channel",
        "delete",
        "list",
        "view",
        "availability",
        "avail",
        "schedule",
        "join",
        "leave",
        "cover",
        "edit",
        "promote",
        "demote",
        "start",
        "stop",
        "member",
        "team",
        "slot",
        "help",
    }
)
ROTATION_DEFAULT_TEAM_NAME: Final[str] = "Team 1"
ROTATION_ROLE_NAME_PREFIX: Final[str] = "Rotation-"

ROTATION_MAX_LEADERS: Final[int] = 25
ROTATION_MAX_MEMBERS: Final[int] = 1000
MAX_ROTATION_TEAMS: Final[int] = 25
MAX_TEAM_SLOTS: Final[int] = 25
MAX_SLOT_PRIORITIES: Final[int] = 25
MAX_STICKY_DISPLAY_GAPS: Final[int] = 25

MAX_SHIFT_DURATION_HOURS: Final[int] = 18
MAX_SHIFT_BLOCKS: Final[int] = (MAX_SHIFT_DURATION_HOURS * 60) // BLOCK_DURATION_MINUTES
MAX_SHIFT_DURATION_SECONDS: Final[int] = MAX_SHIFT_DURATION_HOURS * 60 * 60
MAX_SHIFT_SPAN: Final[timedelta] = timedelta(hours=MAX_SHIFT_DURATION_HOURS)
DEFAULT_SEED_BLOCK_COUNT: Final[int] = 1

IMMINENT_CUTOFF_MINUTES: Final[int] = 15
CHECKIN_LEAD_MINUTES: Final[int] = 15
CHECKIN_EXPIRY_BEFORE_START_MINUTES: Final[int] = 5
FILL_PING_BATCH_SIZE: Final[int] = 10
FILL_PING_INTERVAL_MINUTES: Final[int] = 5
MIN_FILL_PING_REMAINING_MINUTES: Final[int] = 15

SCHEDULE_HORIZON_HOURS: Final[int] = 24
SCHEDULE_HORIZON_BLOCKS: Final[int] = (SCHEDULE_HORIZON_HOURS * 60) // BLOCK_DURATION_MINUTES
SCHEDULE_HORIZON_MIN_HOURS: Final[int] = 18
SCHEDULE_HORIZON_MIN_BLOCKS: Final[int] = (SCHEDULE_HORIZON_MIN_HOURS * 60) // BLOCK_DURATION_MINUTES
SCHEDULE_VIEW_HOURS: Final[int] = 12
SCHEDULE_VIEW_BLOCKS: Final[int] = (SCHEDULE_VIEW_HOURS * 60) // BLOCK_DURATION_MINUTES

PLAYTIME_FAIRNESS_WINDOW_DAYS: Final[int] = 7
BLOCK_RETENTION_HOURS: Final[int] = 24
TERMINAL_CHECKIN_RETENTION_HOURS: Final[int] = 24
TERMINAL_FILL_RETENTION_HOURS: Final[int] = 24
OPT_OUT_RETENTION_HOURS: Final[int] = 24
PLAYTIME_SESSION_RETENTION_DAYS: Final[int] = 14


class RotationStopReason(StrEnum):
    """Reasons a running rotation transitioned to stopped."""

    MANUAL = "manual"
    CHANNEL_DELETED = "channel_deleted"
    CHANNEL_LOCKED = "channel_locked"
    MISSING_PERMISSIONS = "missing_permissions"


class RotationMemberRemoveReason(StrEnum):
    """Reasons a player left or was removed from a rotation roster."""

    LEFT = "left"
    REMOVED = "removed"
    GUILD_LEFT = "guild_left"
    RESTRICTED = "restricted"


class RotationBlockVacateReason(StrEnum):
    """Reasons one or more 30-minute blocks were vacated from a slot."""

    COVER_REQUESTED = "cover_requested"
    CHECKIN_DECLINED = "checkin_declined"
    CHECKIN_EXPIRED = "checkin_expired"
    SHIFT_DROPPED = "shift_dropped"
    SLOT_UNASSIGNED = "slot_unassigned"
    MEMBER_REMOVED = "member_removed"
    RESTRICTED = "restricted"
    ELIGIBILITY_LOST = "eligibility_lost"
    AVAILABILITY_CHANGED = "availability_changed"
    ROTATION_STOPPED = "rotation_stopped"
    SLOT_DELETED = "slot_deleted"
    SWAPPED = "swapped"
