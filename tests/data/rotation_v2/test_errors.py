"""Unit tests for rotation v2 error hierarchy and enum discriminator validation."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from data.rotation_v2.constants import RotationStatus
from data.rotation_v2.errors import (
    RotationAliasAlreadyExistsError,
    RotationBlockConflictError,
    RotationChannelAlreadyBoundError,
    RotationExclusivityConflictKind,
    RotationFillConflictKind,
    RotationFillRequestConflictError,
    RotationLastSlotGuardError,
    RotationLastSlotTargetKind,
    RotationNotFoundError,
    RotationPlaytimeSessionConflictError,
    RotationPlaytimeSessionNotFoundError,
    RotationStatusConflictError,
    RotationV2DataError,
)


def _utc(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 19, hour, minute, 0, tzinfo=UTC)


def test_error_enums_match_expected_wire_values():
    assert [k.value for k in RotationExclusivityConflictKind] == ["slot", "server_user"]
    assert [k.value for k in RotationFillConflictKind] == ["slot_gap", "active_holder"]
    assert [k.value for k in RotationLastSlotTargetKind] == ["team", "slot"]


def test_errors_carry_structured_context():
    not_found = RotationNotFoundError(alias="map1")
    assert isinstance(not_found, RotationV2DataError)
    assert "map1" in str(not_found)

    alias_err = RotationAliasAlreadyExistsError(server_id=1, alias="map1")
    assert alias_err.alias == "map1"

    channel_err = RotationChannelAlreadyBoundError(server_id=1, channel_id=2, owner_alias="map1")
    assert channel_err.owner_alias == "map1"
    assert str(channel_err) == "Channel '2' is already bound to rotation 'map1'"

    channel_no_alias = RotationChannelAlreadyBoundError(server_id=1, channel_id=2)
    assert channel_no_alias.owner_alias is None
    assert str(channel_no_alias) == "Channel '2' is already bound to another rotation"

    conflict = RotationBlockConflictError(
        block_start_utc=_utc(6, 0),
        conflict_kind=RotationExclusivityConflictKind.SERVER_USER,
        user_id=99,
    )
    assert conflict.conflict_kind is RotationExclusivityConflictKind.SERVER_USER
    assert "server_user" in str(conflict)

    fill_default = RotationFillRequestConflictError(slot_id=uuid4())
    assert fill_default.conflict_kind is RotationFillConflictKind.SLOT_GAP
    assert "slot_gap" in str(fill_default)

    fill_holder = RotationFillRequestConflictError(
        slot_id=uuid4(),
        conflict_kind=RotationFillConflictKind.ACTIVE_HOLDER,
    )
    assert fill_holder.conflict_kind is RotationFillConflictKind.ACTIVE_HOLDER
    assert "active_holder" in str(fill_holder)

    playtime_conflict = RotationPlaytimeSessionConflictError(
        conflict_kind=RotationExclusivityConflictKind.SLOT,
        slot_id=uuid4(),
    )
    assert playtime_conflict.conflict_kind is RotationExclusivityConflictKind.SLOT
    assert "slot" in str(playtime_conflict)

    session_id = uuid4()
    session_not_found = RotationPlaytimeSessionNotFoundError(session_id=session_id)
    assert isinstance(session_not_found, RotationV2DataError)
    assert session_not_found.session_id == session_id
    assert str(session_id) in str(session_not_found)

    status_err = RotationStatusConflictError(
        current_status=RotationStatus.STOPPED,
        expected_status=RotationStatus.RUNNING,
    )
    assert status_err.expected_status is RotationStatus.RUNNING

    team_guard = RotationLastSlotGuardError(target_kind=RotationLastSlotTargetKind.TEAM)
    assert team_guard.target_kind is RotationLastSlotTargetKind.TEAM
    assert "last slotted team" in str(team_guard)

    slot_guard = RotationLastSlotGuardError(target_kind=RotationLastSlotTargetKind.SLOT)
    assert slot_guard.target_kind is RotationLastSlotTargetKind.SLOT
    assert "last remaining slot" in str(slot_guard)


def test_error_discriminators_reject_raw_strings_and_invalid_values():
    with pytest.raises(ValueError, match="RotationExclusivityConflictKind"):
        RotationBlockConflictError(
            block_start_utc=_utc(6, 0),
            conflict_kind="server_user",  # type: ignore[arg-type]
        )

    with pytest.raises(ValueError, match="RotationFillConflictKind"):
        RotationFillRequestConflictError(
            slot_id=uuid4(),
            conflict_kind="slot_gap",  # type: ignore[arg-type]
        )

    with pytest.raises(ValueError, match="RotationExclusivityConflictKind"):
        RotationPlaytimeSessionConflictError(
            conflict_kind="slot",  # type: ignore[arg-type]
        )

    with pytest.raises(ValueError, match="current_status must be a RotationStatus"):
        RotationStatusConflictError(
            current_status="stopped",  # type: ignore[arg-type]
            expected_status=RotationStatus.RUNNING,
        )

    with pytest.raises(ValueError, match="expected_status must be a RotationStatus"):
        RotationStatusConflictError(
            current_status=RotationStatus.STOPPED,
            expected_status="running",  # type: ignore[arg-type]
        )

    with pytest.raises(ValueError, match="RotationLastSlotTargetKind"):
        RotationLastSlotGuardError(target_kind="team")  # type: ignore[arg-type]
