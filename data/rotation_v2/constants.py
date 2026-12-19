"""Constants and enums for the standalone rotation v2 data layer."""

from enum import StrEnum
from typing import Final

ROTATION_NAME_MAX_LENGTH: Final[int] = 50
ROTATION_ALIAS_MAX_LENGTH: Final[int] = 8
ROTATION_ALIAS_PATTERN: Final[str] = r"^[a-z0-9_-]{1,8}$"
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
ROTATION_DESCRIPTION_MAX_LENGTH: Final[int] = 200
ROTATION_TEAM_NAME_MAX_LENGTH: Final[int] = 50
ROTATION_SLOT_NAME_MAX_LENGTH: Final[int] = 30
ROTATION_DEFAULT_TEAM_NAME: Final[str] = "Team 1"

ROTATION_MAX_LEADERS: Final[int] = 25
ROTATION_MAX_MEMBERS: Final[int] = 1000
MAX_ROTATION_TEAMS: Final[int] = 25
MAX_TEAM_SLOTS: Final[int] = 25
MAX_SLOT_PRIORITIES: Final[int] = 25
MAX_STICKY_CLAIMABLE_GAPS: Final[int] = 25
DEFAULT_ROTATION_PAGE_SIZE: Final[int] = 25
DEFAULT_ROTATION_MEMBERS_PAGE_SIZE: Final[int] = 15

BLOCK_DURATION_MINUTES: Final[int] = 30
BLOCK_DURATION_SECONDS: Final[int] = BLOCK_DURATION_MINUTES * 60
BLOCKS_PER_DAY: Final[int] = 48
MAX_SHIFT_DURATION_HOURS: Final[int] = 18
MAX_SHIFT_BLOCKS: Final[int] = (MAX_SHIFT_DURATION_HOURS * 60) // BLOCK_DURATION_MINUTES
MAX_SHIFT_DURATION_SECONDS: Final[int] = MAX_SHIFT_DURATION_HOURS * 60 * 60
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


class RotationAccess(StrEnum):
    """Join access modes for a rotation."""

    PUBLIC = "public"
    PRIVATE = "private"


class RotationStatus(StrEnum):
    """Lifecycle states for a channel-bound rotation."""

    STOPPED = "stopped"
    RUNNING = "running"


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


class RotationBlockSource(StrEnum):
    """How a 30-minute rotation block assignment was created."""

    AUTO = "auto"
    MANUAL = "manual"
    CLAIM = "claim"
    SEED = "seed"


class RotationBlockState(StrEnum):
    """Confirmation and cover state for an assigned 30-minute block."""

    UNCONFIRMED = "unconfirmed"
    CONFIRMED = "confirmed"
    NEEDS_COVER = "needs_cover"


class RotationCheckinStatus(StrEnum):
    """Lifecycle states for a 2-stage shift check-in prompt."""

    PINGED = "pinged"
    CONFIRMED = "confirmed"
    DECLINED = "declined"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class RotationFillReason(StrEnum):
    """Reasons an active fill request was opened for a slot gap."""

    COVER_REQUESTED = "cover_requested"
    CHECKIN_DECLINED = "checkin_declined"
    CHECKIN_EXPIRED = "checkin_expired"
    SHIFT_DROPPED = "shift_dropped"
    SLOT_UNASSIGNED = "slot_unassigned"
    MEMBER_REMOVED = "member_removed"
    RESTRICTED = "restricted"
    ROTATION_STARTED = "rotation_started"


class RotationFillStatus(StrEnum):
    """Lifecycle states for a fill or cover request."""

    ACTIVE = "active"
    FILLED = "filled"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class RotationOptOutReason(StrEnum):
    """Reasons a player is opted out of auto-scheduling for a 30-minute block."""

    COVER_REQUESTED = "cover_requested"
    CHECKIN_DECLINED = "checkin_declined"
    CHECKIN_EXPIRED = "checkin_expired"
    SHIFT_DROPPED = "shift_dropped"
    SLOT_UNASSIGNED = "slot_unassigned"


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


class RotationPlaytimeEndReason(StrEnum):
    """Reasons an active second-level playtime session was closed."""

    SHIFT_ENDED = "shift_ended"
    CLAIMED_HANDOFF = "claimed_handoff"
    DROPPED = "dropped"
    UNASSIGNED = "unassigned"
    OVERWRITTEN = "overwritten"
    SWAPPED = "swapped"
    MEMBER_REMOVED = "member_removed"
    RESTRICTED = "restricted"
    ROTATION_STOPPED = "rotation_stopped"
    SLOT_DELETED = "slot_deleted"


class RotationWakeKind(StrEnum):
    """Scheduled wake trigger categories for the rotation background runner."""

    CHECKIN_DUE = "checkin_due"
    CHECKIN_DEADLINE = "checkin_deadline"
    FILL_PING_DUE = "fill_ping_due"
    FILL_BLOCK_ROLLOVER = "fill_block_rollover"
    FILL_EXPIRE = "fill_expire"
    HORIZON_REPLENISH = "horizon_replenish"
    PLAYTIME_BOUNDARY = "playtime_boundary"
