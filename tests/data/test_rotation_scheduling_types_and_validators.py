from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from pydantic import ValidationError

from data.rotation.constants import RotationCheckinStatus, RotationShiftSource
from data.rotation.types import (
    RotationShiftEndUpdate,
    RotationShiftWrite,
    RunningRotationRef,
)
from data.rotation.validators import (
    GetRotationSchedulingSnapshotInput,
    GetRunningRotationsInput,
    StartRotationInput,
    StopRotationInput,
    SyncRotationShiftsInput,
)


def test_rotation_shift_write_normalizes_utc_and_enforces_duration_bounds() -> None:
    est = timezone(timedelta(hours=-5))
    start_est = datetime(2026, 12, 16, 10, 0, tzinfo=est)
    end_est = start_est + timedelta(hours=18)

    write = RotationShiftWrite(
        slot_id=uuid4(),
        user_id=123456,
        start_utc=start_est,
        end_utc=end_est,
        source=RotationShiftSource.AUTO,
        checkin_status=RotationCheckinStatus.PENDING,
    )
    assert write.start_utc == datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
    assert write.end_utc == datetime(2026, 12, 17, 9, 0, tzinfo=UTC)

    with pytest.raises(ValueError, match="end_utc must be after start_utc"):
        RotationShiftWrite(
            slot_id=uuid4(),
            user_id=123456,
            start_utc=start_est,
            end_utc=start_est,
            source=RotationShiftSource.AUTO,
            checkin_status=RotationCheckinStatus.PENDING,
        )

    with pytest.raises(ValueError, match="18 hours"):
        RotationShiftWrite(
            slot_id=uuid4(),
            user_id=123456,
            start_utc=start_est,
            end_utc=start_est + timedelta(hours=18, minutes=30),
            source=RotationShiftSource.AUTO,
            checkin_status=RotationCheckinStatus.PENDING,
        )

    with pytest.raises(ValueError, match="user_id must be a positive integer"):
        RotationShiftWrite(
            slot_id=uuid4(),
            user_id=0,
            start_utc=start_est,
            end_utc=start_est + timedelta(hours=1),
            source=RotationShiftSource.AUTO,
            checkin_status=RotationCheckinStatus.PENDING,
        )

    with pytest.raises(ValueError, match="slot_id must be a UUID"):
        RotationShiftWrite(
            slot_id="not-a-uuid",  # type: ignore[arg-type]
            user_id=123456,
            start_utc=start_est,
            end_utc=start_est + timedelta(hours=1),
            source=RotationShiftSource.AUTO,
            checkin_status=RotationCheckinStatus.PENDING,
        )

    with pytest.raises(ValueError, match="source must be a RotationShiftSource value"):
        RotationShiftWrite(
            slot_id=uuid4(),
            user_id=123456,
            start_utc=start_est,
            end_utc=start_est + timedelta(hours=1),
            source="auto",  # type: ignore[arg-type]
            checkin_status=RotationCheckinStatus.PENDING,
        )

    with pytest.raises(ValueError, match="checkin_status must be a RotationCheckinStatus value"):
        RotationShiftWrite(
            slot_id=uuid4(),
            user_id=123456,
            start_utc=start_est,
            end_utc=start_est + timedelta(hours=1),
            source=RotationShiftSource.AUTO,
            checkin_status="pending",  # type: ignore[arg-type]
        )


def test_rotation_shift_end_update_and_running_ref_normalize_utc() -> None:
    est = timezone(timedelta(hours=-5))
    ts = datetime(2026, 12, 16, 10, 0, tzinfo=est)

    update = RotationShiftEndUpdate(shift_id=uuid4(), new_end_utc=ts)
    assert update.new_end_utc == datetime(2026, 12, 16, 15, 0, tzinfo=UTC)

    with pytest.raises(ValueError, match="shift_id must be a UUID"):
        RotationShiftEndUpdate(shift_id="not-a-uuid", new_end_utc=ts)  # type: ignore[arg-type]

    ref_with_ts = RunningRotationRef(rotation_id=uuid4(), started_at=ts)
    assert ref_with_ts.started_at == datetime(2026, 12, 16, 15, 0, tzinfo=UTC)

    ref_none = RunningRotationRef(rotation_id=uuid4(), started_at=None)
    assert ref_none.started_at is None


def test_get_rotation_scheduling_snapshot_input_bounds() -> None:
    base = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    valid = GetRotationSchedulingSnapshotInput(
        rotation_id=uuid4(),
        server_id=111,
        window_start_utc=base,
        window_end_utc=base + timedelta(hours=24),
        history_start_utc=base - timedelta(days=7),
        probe_end_utc=base + timedelta(hours=24, minutes=30),
    )
    assert valid.server_id == 111

    with pytest.raises(ValidationError, match="window_end_utc must be after window_start_utc"):
        GetRotationSchedulingSnapshotInput(
            rotation_id=uuid4(),
            server_id=111,
            window_start_utc=base,
            window_end_utc=base,
            history_start_utc=base - timedelta(days=7),
            probe_end_utc=base + timedelta(minutes=30),
        )

    with pytest.raises(ValidationError, match="history_start_utc must be on or before window_start_utc"):
        GetRotationSchedulingSnapshotInput(
            rotation_id=uuid4(),
            server_id=111,
            window_start_utc=base,
            window_end_utc=base + timedelta(hours=24),
            history_start_utc=base + timedelta(minutes=30),
            probe_end_utc=base + timedelta(hours=24, minutes=30),
        )

    with pytest.raises(ValidationError, match="probe_end_utc must be on or after window_end_utc"):
        GetRotationSchedulingSnapshotInput(
            rotation_id=uuid4(),
            server_id=111,
            window_start_utc=base,
            window_end_utc=base + timedelta(hours=24),
            history_start_utc=base - timedelta(days=7),
            probe_end_utc=base + timedelta(hours=23),
        )


def test_sync_rotation_shifts_input_validates_disjoint_and_unique_ids() -> None:
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    del_id = uuid4()
    upd_id = uuid4()
    shift = RotationShiftWrite(
        slot_id=uuid4(),
        user_id=999,
        start_utc=now + timedelta(minutes=30),
        end_utc=now + timedelta(hours=2),
        source=RotationShiftSource.AUTO,
        checkin_status=RotationCheckinStatus.PENDING,
    )

    valid = SyncRotationShiftsInput(
        rotation_id=uuid4(),
        server_id=222,
        curr_time=now,
        horizon_end_utc=now + timedelta(hours=24),
        delete_shift_ids=[del_id, del_id],
        end_updates=[RotationShiftEndUpdate(shift_id=upd_id, new_end_utc=now + timedelta(hours=3))],
        new_shifts=[shift],
    )
    assert valid.delete_shift_ids == (del_id,)
    assert len(valid.end_updates) == 1
    assert len(valid.new_shifts) == 1

    with pytest.raises(ValidationError, match="duplicate shift_id"):
        SyncRotationShiftsInput(
            rotation_id=uuid4(),
            server_id=222,
            curr_time=now,
            end_updates=[
                RotationShiftEndUpdate(shift_id=upd_id, new_end_utc=now + timedelta(hours=3)),
                RotationShiftEndUpdate(shift_id=upd_id, new_end_utc=now + timedelta(hours=4)),
            ],
        )

    with pytest.raises(ValidationError, match="both delete_shift_ids and end_updates"):
        SyncRotationShiftsInput(
            rotation_id=uuid4(),
            server_id=222,
            curr_time=now,
            delete_shift_ids=[upd_id],
            end_updates=[RotationShiftEndUpdate(shift_id=upd_id, new_end_utc=now + timedelta(hours=3))],
        )

    with pytest.raises(ValidationError, match="horizon_end_utc must be after curr_time"):
        SyncRotationShiftsInput(
            rotation_id=uuid4(),
            server_id=222,
            curr_time=now,
            horizon_end_utc=now,
        )

    for bad_iterable in ("not-an-iterable", {"a": 1}, 42):
        with pytest.raises(ValidationError, match="must be an iterable"):
            SyncRotationShiftsInput(
                rotation_id=uuid4(),
                server_id=222,
                curr_time=now,
                delete_shift_ids=bad_iterable,  # type: ignore[arg-type]
            )
        with pytest.raises(ValidationError, match="must be an iterable"):
            SyncRotationShiftsInput(
                rotation_id=uuid4(),
                server_id=222,
                curr_time=now,
                end_updates=bad_iterable,  # type: ignore[arg-type]
            )
        with pytest.raises(ValidationError, match="must be an iterable"):
            SyncRotationShiftsInput(
                rotation_id=uuid4(),
                server_id=222,
                curr_time=now,
                new_shifts=bad_iterable,  # type: ignore[arg-type]
            )


def test_start_stop_and_running_rotations_validators() -> None:
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    running_in = GetRunningRotationsInput(server_id="333")
    assert running_in.server_id == 333

    start_in = StartRotationInput(
        rotation_id=uuid4(),
        server_id=333,
        started_at=now,
        horizon_end_utc=now + timedelta(hours=24),
    )
    assert start_in.new_shifts == ()

    with pytest.raises(ValidationError, match="horizon_end_utc must be after started_at"):
        StartRotationInput(
            rotation_id=uuid4(),
            server_id=333,
            started_at=now,
            horizon_end_utc=now,
        )

    stop_in = StopRotationInput(
        rotation_id=uuid4(),
        server_id=333,
        curr_time=now,
        allow_already_stopped=True,
    )
    assert stop_in.allow_already_stopped is True
