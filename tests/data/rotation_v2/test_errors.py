"""Unit tests for rotation v2 persistence error hierarchy and enum discriminators."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from data.rotation_v2.errors import (
    RotationAliasAlreadyExistsError,
    RotationBlockConflictError,
    RotationChannelAlreadyBoundError,
    RotationCheckinConflictError,
    RotationCheckinNotFoundError,
    RotationExclusivityConflictKind,
    RotationFillConflictKind,
    RotationFillRequestConflictError,
    RotationFillRequestNotFoundError,
    RotationNotFoundError,
    RotationPlaytimeSessionConflictError,
    RotationPlaytimeSessionNotFoundError,
    RotationPriorityNonMemberError,
    RotationRoleAlreadyAssignedError,
    RotationSlotNameAlreadyExistsError,
    RotationSlotNotFoundError,
    RotationSlotSeedConflictError,
    RotationTeamNameAlreadyExistsError,
    RotationTeamNotFoundError,
    RotationV2DataError,
)


def _utc(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 19, hour, minute, 0, tzinfo=UTC)


def test_error_enums_match_expected_wire_values():
    assert [k.value for k in RotationExclusivityConflictKind] == ["slot", "server_user"]
    assert [k.value for k in RotationFillConflictKind] == ["slot_gap", "active_holder"]


def test_not_found_and_conflict_errors_carry_structured_context():
    not_found = RotationNotFoundError(alias="map1")
    assert isinstance(not_found, RotationV2DataError)
    assert "map1" in str(not_found)

    team_id = uuid4()
    slot_id = uuid4()
    checkin_id = uuid4()
    fill_id = uuid4()
    session_id = uuid4()

    assert str(team_id) in str(RotationTeamNotFoundError(team_id=team_id))
    assert str(slot_id) in str(RotationSlotNotFoundError(slot_id=slot_id))
    assert str(checkin_id) in str(RotationCheckinNotFoundError(checkin_id=checkin_id))
    assert str(fill_id) in str(RotationFillRequestNotFoundError(fill_request_id=fill_id))
    session_not_found = RotationPlaytimeSessionNotFoundError(session_id=session_id)
    assert isinstance(session_not_found, RotationV2DataError)
    assert session_not_found.session_id == session_id
    assert str(session_id) in str(session_not_found)

    alias_err = RotationAliasAlreadyExistsError(server_id=1, alias="map1")
    assert alias_err.alias == "map1"

    channel_err = RotationChannelAlreadyBoundError(server_id=1, channel_id=2, owner_alias="map1")
    assert channel_err.owner_alias == "map1"
    assert str(channel_err) == "Channel '2' is already bound to rotation 'map1'"

    channel_no_alias = RotationChannelAlreadyBoundError(server_id=1, channel_id=2)
    assert channel_no_alias.owner_alias is None
    assert str(channel_no_alias) == "Channel '2' is already bound to another rotation"

    assert RotationRoleAlreadyAssignedError(server_id=1, role_id=3).role_id == 3
    assert RotationTeamNameAlreadyExistsError(rotation_id=uuid4(), name="Team 1").name == "Team 1"
    assert RotationSlotNameAlreadyExistsError(team_id=team_id, name="Top").name == "Top"

    conflict = RotationBlockConflictError(
        block_start_utc=_utc(6, 0),
        conflict_kind=RotationExclusivityConflictKind.SERVER_USER,
        user_id=99,
    )
    assert conflict.conflict_kind is RotationExclusivityConflictKind.SERVER_USER
    assert "server_user" in str(conflict)

    seed_conflict = RotationSlotSeedConflictError(user_id=99, existing_slot_id=slot_id)
    assert seed_conflict.existing_slot_id == slot_id

    checkin_conflict = RotationCheckinConflictError(slot_id=slot_id, shift_start_utc=_utc(6, 0))
    assert checkin_conflict.slot_id == slot_id

    fill_default = RotationFillRequestConflictError(slot_id=slot_id)
    assert fill_default.conflict_kind is RotationFillConflictKind.SLOT_GAP
    assert "slot_gap" in str(fill_default)

    fill_holder = RotationFillRequestConflictError(
        slot_id=slot_id,
        conflict_kind=RotationFillConflictKind.ACTIVE_HOLDER,
    )
    assert fill_holder.conflict_kind is RotationFillConflictKind.ACTIVE_HOLDER
    assert "active_holder" in str(fill_holder)

    playtime_conflict = RotationPlaytimeSessionConflictError(
        conflict_kind=RotationExclusivityConflictKind.SLOT,
        slot_id=slot_id,
    )
    assert playtime_conflict.conflict_kind is RotationExclusivityConflictKind.SLOT
    assert "slot" in str(playtime_conflict)

    non_member = RotationPriorityNonMemberError(non_member_user_ids=[10, 20])
    assert non_member.non_member_user_ids == (10, 20)


def test_error_discriminators_reject_raw_strings():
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
