"""Unit tests for derived types in `services.rotation_v2.types`."""

from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import pytest

from data.rotation_v2.constants import RotationBlockSource, RotationBlockState
from services.rotation_v2.types import RotationShiftRun


def _utc(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 19, hour, minute, 0, tzinfo=UTC)


def test_rotation_shift_run_computes_block_count_and_normalizes_utc():
    run = RotationShiftRun(
        rotation_id=uuid4(),
        slot_id=uuid4(),
        user_id=5,
        start_utc=datetime(2026, 12, 19, 6, 0, 0),
        end_utc=datetime(2026, 12, 19, 3, 30, 0, tzinfo=timezone(timedelta(hours=-5))),
        state=RotationBlockState.CONFIRMED,
        sources=(RotationBlockSource.AUTO, RotationBlockSource.CLAIM),
    )
    assert run.start_utc == _utc(6, 0)
    assert run.start_utc.tzinfo is UTC
    assert run.end_utc == _utc(8, 30)
    assert run.end_utc.tzinfo is UTC
    assert run.block_count == 5

    # Runs longer than 18 hours are allowed here; the 18-hour policy cap lives in services.rotation_v2.policies.
    extended_run = RotationShiftRun(
        rotation_id=run.rotation_id,
        slot_id=run.slot_id,
        user_id=5,
        start_utc=_utc(0, 0),
        end_utc=_utc(20, 0),
        state=RotationBlockState.CONFIRMED,
        sources=(RotationBlockSource.CLAIM,),
    )
    assert extended_run.block_count == 40


def test_rotation_shift_run_rejects_invalid_windows_and_sources():
    rotation_id = uuid4()
    slot_id = uuid4()

    with pytest.raises(ValueError, match="start_utc must align to a UTC :00 or :30 boundary"):
        RotationShiftRun(
            rotation_id=rotation_id,
            slot_id=slot_id,
            user_id=5,
            start_utc=_utc(6, 15),
            end_utc=_utc(7, 0),
            state=RotationBlockState.CONFIRMED,
            sources=(RotationBlockSource.AUTO,),
        )

    with pytest.raises(ValueError, match="end_utc must align to a UTC :00 or :30 boundary"):
        RotationShiftRun(
            rotation_id=rotation_id,
            slot_id=slot_id,
            user_id=5,
            start_utc=_utc(6, 0),
            end_utc=_utc(6, 45),
            state=RotationBlockState.CONFIRMED,
            sources=(RotationBlockSource.AUTO,),
        )

    for bad_end in (_utc(6, 0), _utc(5, 30)):
        with pytest.raises(ValueError, match="end_utc must be after start_utc"):
            RotationShiftRun(
                rotation_id=rotation_id,
                slot_id=slot_id,
                user_id=5,
                start_utc=_utc(6, 0),
                end_utc=bad_end,
                state=RotationBlockState.CONFIRMED,
                sources=(RotationBlockSource.AUTO,),
            )

    with pytest.raises(ValueError, match="RotationBlockState"):
        RotationShiftRun(
            rotation_id=rotation_id,
            slot_id=slot_id,
            user_id=5,
            start_utc=_utc(6, 0),
            end_utc=_utc(7, 0),
            state="confirmed",  # type: ignore[arg-type]
            sources=(RotationBlockSource.AUTO,),
        )

    for bad_sources in ((), [RotationBlockSource.AUTO]):
        with pytest.raises(ValueError, match="non-empty tuple of RotationBlockSource"):
            RotationShiftRun(
                rotation_id=rotation_id,
                slot_id=slot_id,
                user_id=5,
                start_utc=_utc(6, 0),
                end_utc=_utc(7, 0),
                state=RotationBlockState.CONFIRMED,
                sources=bad_sources,  # type: ignore[arg-type]
            )

    with pytest.raises(ValueError, match="only RotationBlockSource values"):
        RotationShiftRun(
            rotation_id=rotation_id,
            slot_id=slot_id,
            user_id=5,
            start_utc=_utc(6, 0),
            end_utc=_utc(7, 0),
            state=RotationBlockState.CONFIRMED,
            sources=("auto",),  # type: ignore[arg-type]
        )

    for locked_source in (RotationBlockSource.CLAIM, RotationBlockSource.SEED):
        with pytest.raises(ValueError, match="cannot have state 'unconfirmed'"):
            RotationShiftRun(
                rotation_id=rotation_id,
                slot_id=slot_id,
                user_id=5,
                start_utc=_utc(6, 0),
                end_utc=_utc(7, 0),
                state=RotationBlockState.UNCONFIRMED,
                sources=(RotationBlockSource.AUTO, locked_source),
            )
