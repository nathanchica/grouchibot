"""Schema, storage, and query constants/enums for the rotation v2 data layer."""

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Final

ROTATION_NAME_MAX_LENGTH: Final[int] = 50
ROTATION_ALIAS_MAX_LENGTH: Final[int] = 8
ROTATION_ALIAS_PATTERN: Final[str] = r"^[a-z0-9_-]{1,8}$"
ROTATION_DESCRIPTION_MAX_LENGTH: Final[int] = 200
ROTATION_TEAM_NAME_MAX_LENGTH: Final[int] = 50
ROTATION_SLOT_NAME_MAX_LENGTH: Final[int] = 30

DEFAULT_ROTATION_PAGE_SIZE: Final[int] = 25
DEFAULT_ROTATION_MEMBERS_PAGE_SIZE: Final[int] = 15
MAX_AUTOCOMPLETE_LIMIT: Final[int] = 25

BLOCK_DURATION_MINUTES: Final[int] = 30
BLOCK_DURATION_SECONDS: Final[int] = BLOCK_DURATION_MINUTES * 60
BLOCKS_PER_DAY: Final[int] = 48


class RotationAccess(StrEnum):
    """Join access modes persisted on a rotation."""

    PUBLIC = "public"
    PRIVATE = "private"


class RotationStatus(StrEnum):
    """Lifecycle states persisted on a channel-bound rotation."""

    STOPPED = "stopped"
    RUNNING = "running"


class RotationBlockSource(StrEnum):
    """How a 30-minute rotation block assignment was created."""

    AUTO = "auto"
    MANUAL = "manual"
    CLAIM = "claim"
    SEED = "seed"


class RotationBlockState(StrEnum):
    """Confirmation and cover state persisted on an assigned 30-minute block."""

    UNCONFIRMED = "unconfirmed"
    CONFIRMED = "confirmed"
    NEEDS_COVER = "needs_cover"


class RotationCheckinStatus(StrEnum):
    """Lifecycle states persisted on a 2-stage shift check-in prompt."""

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
    """Lifecycle states persisted on a fill or cover request."""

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
    """Scheduled wake trigger categories returned by wake-read queries."""

    CHECKIN_DUE = "checkin_due"
    CHECKIN_DEADLINE = "checkin_deadline"
    FILL_PING_DUE = "fill_ping_due"
    FILL_BLOCK_ROLLOVER = "fill_block_rollover"
    FILL_EXPIRE = "fill_expire"
    HORIZON_REPLENISH = "horizon_replenish"
    PLAYTIME_BOUNDARY = "playtime_boundary"


WAKE_KIND_PRIORITY: Final[Mapping[RotationWakeKind, int]] = MappingProxyType(
    {
        RotationWakeKind.PLAYTIME_BOUNDARY: 0,
        RotationWakeKind.FILL_EXPIRE: 1,
        RotationWakeKind.CHECKIN_DEADLINE: 2,
        RotationWakeKind.FILL_BLOCK_ROLLOVER: 3,
        RotationWakeKind.FILL_PING_DUE: 4,
        RotationWakeKind.CHECKIN_DUE: 5,
        RotationWakeKind.HORIZON_REPLENISH: 6,
    }
)
