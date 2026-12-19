"""Unit tests for rotation v2 constants and enum wire values."""

from data.rotation_v2.constants import (
    OPT_OUT_RETENTION_HOURS,
    PLAYTIME_SESSION_RETENTION_DAYS,
    RotationAccess,
    RotationBlockSource,
    RotationBlockState,
    RotationBlockVacateReason,
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationMemberRemoveReason,
    RotationOptOutReason,
    RotationPlaytimeEndReason,
    RotationStatus,
    RotationStopReason,
    RotationWakeKind,
)


def test_enums_match_expected_wire_values():
    assert [a.value for a in RotationAccess] == ["public", "private"]
    assert [s.value for s in RotationStatus] == ["stopped", "running"]
    assert [r.value for r in RotationStopReason] == [
        "manual",
        "channel_deleted",
        "channel_locked",
        "missing_permissions",
    ]
    assert [r.value for r in RotationMemberRemoveReason] == ["left", "removed", "guild_left", "restricted"]
    assert [s.value for s in RotationBlockSource] == ["auto", "manual", "claim", "seed"]
    assert [s.value for s in RotationBlockState] == ["unconfirmed", "confirmed", "needs_cover"]
    assert [s.value for s in RotationCheckinStatus] == ["pinged", "confirmed", "declined", "expired", "cancelled"]
    assert [s.value for s in RotationFillStatus] == ["active", "filled", "expired", "cancelled"]
    assert RotationFillReason.ROTATION_STARTED.value == "rotation_started"
    assert RotationFillReason.RESTRICTED.value == "restricted"
    assert RotationOptOutReason.CHECKIN_EXPIRED.value == "checkin_expired"
    assert RotationBlockVacateReason.AVAILABILITY_CHANGED.value == "availability_changed"
    assert RotationBlockVacateReason.SWAPPED.value == "swapped"
    assert RotationPlaytimeEndReason.CLAIMED_HANDOFF.value == "claimed_handoff"
    assert RotationWakeKind.FILL_BLOCK_ROLLOVER.value == "fill_block_rollover"
    assert OPT_OUT_RETENTION_HOURS == 24
    assert PLAYTIME_SESSION_RETENTION_DAYS == 14
