from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from data.common.errors import RotationSlotAlreadyOpenError
from data.rotation.constants import RotationCheckinStatus, RotationShiftSource
from data.rotation.executors.overrides import vacate_contiguous_slot_chain
from tests.data.rotation_overrides.helpers import compile_pg, make_shift, mock_session


async def test_vacate_contiguous_slot_chain_open_error_live_and_future_tie_clamping() -> None:
    rid = uuid4()
    slot_id = uuid4()
    now = datetime(2026, 12, 16, 12, 10, tzinfo=UTC)

    # Open slot raises RotationSlotAlreadyOpenError.
    session_open = mock_session()
    session_open.scalar.return_value = None
    with pytest.raises(RotationSlotAlreadyOpenError) as exc_open:
        await vacate_contiguous_slot_chain(
            session=session_open,
            rotation_id=rid,
            slot_id=slot_id,
            target_utc=now,
            is_now=True,
            curr_time=now,
        )
    assert exc_open.value.slot_id == slot_id
    assert exc_open.value.target_utc == now

    # Multi-row contiguous chain: [10:00, 12:00) AUTO + [12:00, 14:00) MANUAL + [14:00, 16:00) AUTO.
    # Plus an unrelated gap shift [18:00, 20:00) for same user (must NOT be vacated!).
    s1 = make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 10, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
        source=RotationShiftSource.AUTO,
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    s2 = make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 14, 0, tzinfo=UTC),
        source=RotationShiftSource.MANUAL,
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    s3 = make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 14, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 16, 0, tzinfo=UTC),
        source=RotationShiftSource.AUTO,
        checkin_status=RotationCheckinStatus.PINGED,
        checkin_message_id=9100,
    )
    s_later = make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 18, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 20, 0, tzinfo=UTC),
        source=RotationShiftSource.AUTO,
        checkin_status=RotationCheckinStatus.PENDING,
    )

    session_live = mock_session()
    session_live.scalar.return_value = s2
    user_scalars = MagicMock()
    user_scalars.all.return_value = [s1, s2, s3, s_later]
    session_live.scalars.return_value = user_scalars
    fill_id = uuid4()
    fill_res = MagicMock()
    fill_res.all.return_value = [SimpleNamespace(id=fill_id, prompt_message_id=9200)]
    session_live.execute.side_effect = [fill_res, MagicMock(), MagicMock(), MagicMock()]

    live_res = await vacate_contiguous_slot_chain(
        session=session_live,
        rotation_id=rid,
        slot_id=slot_id,
        target_utc=now,
        is_now=True,
        curr_time=now,
    )
    assert live_res.removed_user_id == 222
    assert live_res.vacated_start_utc == now
    assert live_res.vacated_end_utc == datetime(2026, 12, 16, 16, 0, tzinfo=UTC)
    assert live_res.cancelled_fill_request_ids == (fill_id,)
    assert live_res.cancelled_fill_prompt_message_ids == (9200,)
    assert live_res.superseded_checkin_message_ids == (9100,)

    # Future [when] in the last 14 minutes (15:50 -> round_nearest=16:00 >= chain_end) falls back to floor_30m (15:30).
    session_future = mock_session()
    session_future.scalar.return_value = s3
    user_scalars_f = MagicMock()
    user_scalars_f.all.return_value = [s1, s2, s3]
    session_future.scalars.return_value = user_scalars_f
    empty_fill_res = MagicMock()
    empty_fill_res.all.return_value = []
    session_future.execute.side_effect = [empty_fill_res, MagicMock(), MagicMock()]

    fut_res = await vacate_contiguous_slot_chain(
        session=session_future,
        rotation_id=rid,
        slot_id=slot_id,
        target_utc=datetime(2026, 12, 16, 15, 50, tzinfo=UTC),
        is_now=False,
        curr_time=now,
    )
    assert fut_res.vacated_start_utc == datetime(2026, 12, 16, 15, 30, tzinfo=UTC)
    assert fut_res.vacated_end_utc == datetime(2026, 12, 16, 16, 0, tzinfo=UTC)


async def test_vacate_contiguous_slot_chain_lower_bound_and_seeking_fill_truncate() -> None:
    rid = uuid4()
    slot_id = uuid4()
    now = datetime(2026, 12, 16, 12, 10, tzinfo=UTC)

    s_seeking = make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=datetime(2026, 12, 16, 13, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 16, 15, 0, tzinfo=UTC),
        checkin_status=RotationCheckinStatus.SEEKING_FILL,
        checkin_message_id=9601,
    )
    session = mock_session()
    session.scalar.return_value = s_seeking
    user_scalars = MagicMock()
    user_scalars.all.return_value = [s_seeking]
    session.scalars.return_value = user_scalars
    fill_res = MagicMock()
    fill_res.all.return_value = []
    session.execute.side_effect = [fill_res, MagicMock(), MagicMock()]

    res = await vacate_contiguous_slot_chain(
        session=session,
        rotation_id=rid,
        slot_id=slot_id,
        target_utc=datetime(2026, 12, 16, 14, 0, tzinfo=UTC),
        is_now=False,
        curr_time=now,
    )
    assert res.superseded_checkin_message_ids == (9601,)

    # Verify user_shifts_stmt includes end_utc >= lower bound so historical rows are not scanned.
    user_shifts_sql, _ = compile_pg(session.scalars.await_args.args[0])
    assert "rotation_shifts.end_utc >=" in user_shifts_sql

    # Truncating a SEEKING_FILL shift starting > now + 15m resets it to PENDING and clears message ID.
    _, trunc_params = compile_pg(session.execute.await_args_list[1].args[0])
    assert trunc_params["end_utc"] == datetime(2026, 12, 16, 14, 0, tzinfo=UTC)
    assert trunc_params["checkin_status"] is RotationCheckinStatus.PENDING
    assert trunc_params["checkin_message_id"] is None
