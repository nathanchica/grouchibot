"""Unit tests for lightweight frozen DTOs in `data.rotation_v2.types`."""

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from data.rotation_v2.constants import (
    RotationAccess,
    RotationBlockSource,
    RotationBlockState,
    RotationPlaytimeEndReason,
    RotationStatus,
    RotationWakeKind,
)
from data.rotation_v2.types import (
    CachedRotationChannelBinding,
    NextWakeDescriptor,
    RosterBatchResult,
    RotationBlockRecord,
    RotationPlaytimeSessionRecord,
    RotationPruneResult,
    RotationRecord,
    RotationSchedulingSnapshot,
    RotationSlotSummary,
    RotationSummary,
    RotationTeamSummary,
)


def _utc(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 19, hour, minute, 0, tzinfo=UTC)


def _make_rotation(*, status: RotationStatus = RotationStatus.STOPPED) -> RotationRecord:
    now = _utc(6, 0)
    return RotationRecord(
        id=uuid4(),
        server_id=100,
        channel_id=200,
        name="Main Rotation",
        alias="main",
        access=RotationAccess.PUBLIC,
        description=None,
        role_id=None,
        status=status,
        horizon_end_utc=_utc(18, 0) if status is RotationStatus.RUNNING else None,
        sticky_message_id=None,
        started_at=now if status is RotationStatus.RUNNING else None,
        created_by=1,
        created_at=now,
        updated_at=now,
    )


def test_read_dtos_are_frozen_and_expose_computed_properties():
    rotation = _make_rotation(status=RotationStatus.RUNNING)
    with pytest.raises(FrozenInstanceError):
        field_name = "alias"
        setattr(rotation, field_name, "other")

    block = RotationBlockRecord(
        slot_id=uuid4(),
        block_start_utc=_utc(6, 0),
        rotation_id=rotation.id,
        server_id=100,
        user_id=5,
        source=RotationBlockSource.AUTO,
        state=RotationBlockState.UNCONFIRMED,
        starts_new_stint=False,
        created_at=_utc(5, 0),
        updated_at=_utc(5, 0),
    )
    assert block.block_end_utc == _utc(6, 30)

    active_session = RotationPlaytimeSessionRecord(
        id=uuid4(),
        rotation_id=rotation.id,
        server_id=100,
        slot_id=block.slot_id,
        user_id=5,
        started_at=_utc(6, 0),
        ended_at=None,
        end_reason=None,
        created_at=_utc(6, 0),
    )
    assert active_session.is_active is True
    assert active_session.elapsed_seconds(as_of_utc=_utc(6, 15)) == 900
    assert active_session.elapsed_seconds(as_of_utc=_utc(5, 45)) == 0

    closed_session = RotationPlaytimeSessionRecord(
        id=uuid4(),
        rotation_id=rotation.id,
        server_id=100,
        slot_id=None,
        user_id=5,
        started_at=_utc(6, 0),
        ended_at=_utc(6, 0) + timedelta(seconds=125),
        end_reason=RotationPlaytimeEndReason.SHIFT_ENDED,
        created_at=_utc(6, 0),
    )
    assert closed_session.is_active is False
    assert closed_session.elapsed_seconds(as_of_utc=_utc(8, 0)) == 125

    slot_summary = RotationSlotSummary(
        slot_id=block.slot_id,
        team_id=uuid4(),
        name="Top",
        sort_order=1,
    )
    team_1 = RotationTeamSummary(
        team_id=slot_summary.team_id,
        name="Team 1",
        sort_order=1,
        slot_count=2,
        slots=(slot_summary,),
    )
    team_2 = RotationTeamSummary(
        team_id=uuid4(),
        name="Team 2",
        sort_order=2,
        slot_count=3,
    )
    summary = RotationSummary(
        rotation=rotation,
        leader_ids=(1,),
        member_count=5,
        teams=(team_1, team_2),
    )
    assert summary.team_count == 2
    assert summary.slot_count == 5
    assert summary.is_member is False

    running_binding = CachedRotationChannelBinding(
        server_id=100,
        channel_id=200,
        rotation_id=rotation.id,
        alias="main",
        status=RotationStatus.RUNNING,
    )
    stopped_binding = CachedRotationChannelBinding(
        server_id=100,
        channel_id=201,
        rotation_id=uuid4(),
        alias="side",
        status=RotationStatus.STOPPED,
    )
    assert running_binding.is_running is True
    assert stopped_binding.is_running is False

    snapshot = RotationSchedulingSnapshot(rotation=rotation, teams=(), slots=(), members=())
    assert snapshot.rotation_blocks == ()
    assert snapshot.rolling_7d_playtime_seconds == ()

    prune = RotationPruneResult()
    assert prune.deleted_blocks_count == 0
    assert prune.deleted_playtime_sessions_count == 0

    wake = NextWakeDescriptor(wake_kind=RotationWakeKind.HORIZON_REPLENISH, wake_at_utc=_utc(7, 0))
    assert wake.rotation_id is None
    batch = RosterBatchResult(rotation_id=rotation.id, changed_user_ids=(1,), skipped_user_ids=(2,))
    assert batch.changed_user_ids == (1,)
