"""Unit tests for rotation v2 storage constants and persisted enum wire values."""

from data.rotation_v2.constants import (
    BLOCK_DURATION_MINUTES,
    BLOCK_DURATION_SECONDS,
    BLOCKS_PER_DAY,
    DEFAULT_ROTATION_MEMBERS_PAGE_SIZE,
    DEFAULT_ROTATION_PAGE_SIZE,
    MAX_AUTOCOMPLETE_LIMIT,
    RotationAccess,
    RotationBlockSource,
    RotationBlockState,
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationOptOutReason,
    RotationPlaytimeEndReason,
    RotationStatus,
    RotationWakeKind,
)


def test_storage_constants_and_enums_match_expected_values():
    assert BLOCK_DURATION_MINUTES == 30
    assert BLOCK_DURATION_SECONDS == 1800
    assert BLOCKS_PER_DAY == 48
    assert DEFAULT_ROTATION_PAGE_SIZE == 25
    assert DEFAULT_ROTATION_MEMBERS_PAGE_SIZE == 15
    assert MAX_AUTOCOMPLETE_LIMIT == 25

    assert [a.value for a in RotationAccess] == ["public", "private"]
    assert [s.value for s in RotationStatus] == ["stopped", "running"]
    assert [s.value for s in RotationBlockSource] == ["auto", "manual", "claim", "seed"]
    assert [s.value for s in RotationBlockState] == ["unconfirmed", "confirmed", "needs_cover"]
    assert [s.value for s in RotationCheckinStatus] == ["pinged", "confirmed", "declined", "expired", "cancelled"]
    assert [s.value for s in RotationFillStatus] == ["active", "filled", "expired", "cancelled"]
    assert RotationFillReason.ROTATION_STARTED.value == "rotation_started"
    assert RotationFillReason.RESTRICTED.value == "restricted"
    assert RotationOptOutReason.CHECKIN_EXPIRED.value == "checkin_expired"
    assert RotationPlaytimeEndReason.CLAIMED_HANDOFF.value == "claimed_handoff"
    assert RotationWakeKind.FILL_BLOCK_ROLLOVER.value == "fill_block_rollover"
