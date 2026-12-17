from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.errors import (
    RotationCheckinStateError,
    RotationClaimGapUnavailableError,
    RotationClaimSelfShiftError,
    RotationFillRequestNotFoundError,
    RotationFillRequestStateError,
    RotationShiftNotFoundError,
    RotationShiftOverlapError,
)
from data.rotation.constants import (
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationOptOutReason,
    RotationShiftSource,
    RotationStatus,
)
from data.rotation.executors.checkins import (
    auto_vacate_unconfirmed_noshow,
    confirm_shift_checkin,
    decline_shift_checkin,
    mark_shift_checkin_pinged,
)
from data.rotation.executors.fills.claim import claim_rotation_gap
from data.rotation.executors.fills.cover import (
    finalize_seeking_fill_shift_and_request,
    prepare_seeking_fill_tail_and_opt_out,
    release_shift_chain_for_cover,
    select_user_cover_target_chain,
)
from data.rotation.executors.fills.requests import (
    create_open_slot_fill_request,
    drop_seeking_fill_shift,
    keep_seeking_fill_shift,
    record_fill_escalation_batch,
)
from data.rotation.models import RotationFillRequest, RotationOptOut, RotationShift


def _mock_session() -> MagicMock:
    session = MagicMock(spec=AsyncSession)
    session.execute = AsyncMock()
    session.scalars = AsyncMock(return_value=MagicMock(all=MagicMock(return_value=[])))
    session.flush = AsyncMock()
    session.add = MagicMock()
    return session


def _scalar_one_or_none_result(value: object) -> MagicMock:
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


def _scalars_all_result(values: list[object]) -> MagicMock:
    res = MagicMock()
    scalars = MagicMock()
    scalars.all.return_value = values
    res.scalars.return_value = scalars
    return res


def _scalars_direct_result(values: list[object]) -> MagicMock:
    scalars = MagicMock()
    scalars.all.return_value = values
    return scalars


def _all_rows_result(rows: list[object]) -> MagicMock:
    res = MagicMock()
    res.all.return_value = rows
    return res


def _make_shift(
    *,
    rotation_id=None,
    server_id: int = 111,
    slot_id=None,
    user_id: int = 222,
    start_utc: datetime,
    end_utc: datetime,
    checkin_status: RotationCheckinStatus = RotationCheckinStatus.PENDING,
    checkin_pinged_at: datetime | None = None,
    checkin_message_id: int | None = None,
    source: RotationShiftSource = RotationShiftSource.AUTO,
) -> RotationShift:
    return RotationShift(
        id=uuid4(),
        rotation_id=rotation_id or uuid4(),
        server_id=server_id,
        slot_id=slot_id or uuid4(),
        user_id=user_id,
        start_utc=start_utc,
        end_utc=end_utc,
        source=source,
        checkin_status=checkin_status,
        checkin_pinged_at=checkin_pinged_at,
        checkin_message_id=checkin_message_id,
    )


def _make_fill_request(
    *,
    rotation_id=None,
    slot_id=None,
    shift_id=None,
    requested_by_user_id: int | None = 222,
    reason: RotationFillReason = RotationFillReason.COVER_REQUESTED,
    gap_start_utc: datetime,
    gap_end_utc: datetime,
    status: RotationFillStatus = RotationFillStatus.ACTIVE,
    pinged_user_ids: list[int] | None = None,
    prompt_message_id: int | None = None,
) -> RotationFillRequest:
    return RotationFillRequest(
        id=uuid4(),
        rotation_id=rotation_id or uuid4(),
        slot_id=slot_id or uuid4(),
        shift_id=shift_id,
        requested_by_user_id=requested_by_user_id,
        reason=reason,
        gap_start_utc=gap_start_utc,
        gap_end_utc=gap_end_utc,
        status=status,
        pinged_user_ids=list(pinged_user_ids or []),
        prompt_message_id=prompt_message_id,
    )


async def test_mark_shift_checkin_pinged_transitions_pending_to_pinged() -> None:
    rid = uuid4()
    t0 = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    now = datetime(2026, 12, 17, 9, 45, tzinfo=UTC)
    shift = _make_shift(rotation_id=rid, start_utc=t0, end_utc=t0 + timedelta(hours=2))

    session = _mock_session()
    session.execute.return_value = _scalar_one_or_none_result(shift)

    updated = await mark_shift_checkin_pinged(
        session=session,
        rotation_id=rid,
        shift_id=shift.id,
        checkin_message_id=999001,
        curr_time=now,
    )
    assert updated.checkin_status is RotationCheckinStatus.PINGED
    assert updated.checkin_pinged_at == now
    assert updated.checkin_message_id == 999001
    assert session.flush.await_count == 1


async def test_mark_shift_checkin_pinged_errors_on_missing_or_wrong_status() -> None:
    rid = uuid4()
    t0 = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    session = _mock_session()
    session.execute.return_value = _scalar_one_or_none_result(None)

    with pytest.raises(RotationShiftNotFoundError):
        await mark_shift_checkin_pinged(
            session=session,
            rotation_id=rid,
            shift_id=uuid4(),
            checkin_message_id=123,
            curr_time=t0,
        )

    confirmed = _make_shift(
        rotation_id=rid,
        start_utc=t0,
        end_utc=t0 + timedelta(hours=1),
        checkin_status=RotationCheckinStatus.CONFIRMED,
    )
    session.execute.return_value = _scalar_one_or_none_result(confirmed)
    with pytest.raises(RotationCheckinStateError):
        await mark_shift_checkin_pinged(
            session=session,
            rotation_id=rid,
            shift_id=confirmed.id,
            checkin_message_id=123,
            curr_time=t0,
        )


async def test_confirm_shift_checkin_validates_holder_ended_and_status() -> None:
    rid = uuid4()
    t0 = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    now = datetime(2026, 12, 17, 9, 47, tzinfo=UTC)
    shift = _make_shift(
        rotation_id=rid,
        user_id=222,
        start_utc=t0,
        end_utc=t0 + timedelta(hours=2),
        checkin_status=RotationCheckinStatus.PINGED,
        checkin_message_id=888001,
    )
    session = _mock_session()
    session.execute.return_value = _scalar_one_or_none_result(shift)

    # Wrong holder sets is_wrong_holder=True.
    with pytest.raises(RotationCheckinStateError) as wrong_holder_exc:
        await confirm_shift_checkin(
            session=session,
            rotation_id=rid,
            shift_id=shift.id,
            user_id=333,
            curr_time=now,
        )
    assert wrong_holder_exc.value.is_wrong_holder is True

    # Ended shift is rejected cleanly.
    with pytest.raises(RotationCheckinStateError) as ended_exc:
        await confirm_shift_checkin(
            session=session,
            rotation_id=rid,
            shift_id=shift.id,
            user_id=222,
            curr_time=t0 + timedelta(hours=2),
        )
    assert ended_exc.value.is_wrong_holder is False

    confirmed, msg_id = await confirm_shift_checkin(
        session=session,
        rotation_id=rid,
        shift_id=shift.id,
        user_id=222,
        curr_time=now,
    )
    assert confirmed.checkin_status is RotationCheckinStatus.CONFIRMED
    assert msg_id == 888001


async def test_decline_shift_checkin_deletes_chain_cancels_fills_and_inserts_opt_out() -> None:
    rid = uuid4()
    slot_id = uuid4()
    t0 = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    now = datetime(2026, 12, 17, 9, 47, tzinfo=UTC)
    shift1 = _make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=t0,
        end_utc=t0 + timedelta(hours=1),
        checkin_status=RotationCheckinStatus.PINGED,
        checkin_message_id=777001,
    )
    shift2 = _make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=t0 + timedelta(hours=1),
        end_utc=t0 + timedelta(hours=3),
        checkin_status=RotationCheckinStatus.NOT_REQUIRED,
    )
    shift_gap = _make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=t0 + timedelta(hours=4),
        end_utc=t0 + timedelta(hours=5),
    )

    session = _mock_session()
    session.execute.side_effect = [
        _scalar_one_or_none_result(shift1),
        _scalars_all_result([shift1, shift2, shift_gap]),
        _all_rows_result([SimpleNamespace(id=uuid4(), prompt_message_id=777099)]),  # cancel_active_fill_requests
        MagicMock(),  # delete_shifts_by_ids
        MagicMock(),  # insert_rotation_opt_out
    ]

    declined = await decline_shift_checkin(
        session=session,
        rotation_id=rid,
        shift_id=shift1.id,
        user_id=222,
        curr_time=now,
    )
    assert declined.slot_id == slot_id
    assert declined.chain_start_utc == t0
    assert declined.chain_end_utc == t0 + timedelta(hours=3)
    assert declined.deleted_shift_ids == (shift1.id, shift2.id)
    assert declined.checkin_message_id == 777001
    assert declined.superseded_checkin_message_ids == ()
    assert declined.cancelled_fill_prompt_message_ids == (777099,)


async def test_auto_vacate_unconfirmed_noshow_rejects_cover_requested_and_handles_expiry() -> None:
    rid = uuid4()
    slot_id = uuid4()
    t0 = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    now = t0 + timedelta(minutes=15)

    shift = _make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=t0,
        end_utc=t0 + timedelta(hours=2),
        checkin_status=RotationCheckinStatus.SEEKING_FILL,
    )
    cover_fill = _make_fill_request(
        rotation_id=rid,
        slot_id=slot_id,
        shift_id=shift.id,
        reason=RotationFillReason.COVER_REQUESTED,
        gap_start_utc=t0,
        gap_end_utc=t0 + timedelta(hours=2),
    )
    session = _mock_session()
    session.execute.side_effect = [
        _scalar_one_or_none_result(shift),
        _scalar_one_or_none_result(cover_fill),
    ]

    with pytest.raises(RotationCheckinStateError):
        await auto_vacate_unconfirmed_noshow(
            session=session,
            rotation_id=rid,
            shift_id=shift.id,
            curr_time=now,
        )

    # Normal case: advances gap_start_utc to curr_time while preserving prompt and pinged users.
    unconfirmed_fill = _make_fill_request(
        rotation_id=rid,
        slot_id=slot_id,
        shift_id=shift.id,
        reason=RotationFillReason.CHECKIN_UNCONFIRMED,
        gap_start_utc=t0,
        gap_end_utc=t0 + timedelta(hours=2),
        pinged_user_ids=[333, 444],
        prompt_message_id=555001,
    )
    session.execute.side_effect = [
        _scalar_one_or_none_result(shift),
        _scalar_one_or_none_result(unconfirmed_fill),
        MagicMock(),  # delete_shifts_by_ids
    ]
    res_slot_id, res_user_id, updated_fill = await auto_vacate_unconfirmed_noshow(
        session=session,
        rotation_id=rid,
        shift_id=shift.id,
        curr_time=now,
    )
    assert res_slot_id == slot_id
    assert res_user_id == 222
    assert updated_fill.shift_id is None
    assert updated_fill.gap_start_utc == now
    assert updated_fill.status is RotationFillStatus.ACTIVE
    assert updated_fill.prompt_message_id == 555001
    assert updated_fill.pinged_user_ids == [333, 444]

    # Boundary case: if gap_end_utc <= curr_time while shift still ends later, mark EXPIRED
    # rather than setting gap_start_utc >= gap_end_utc.
    short_fill = _make_fill_request(
        rotation_id=rid,
        slot_id=slot_id,
        shift_id=shift.id,
        reason=RotationFillReason.CHECKIN_UNCONFIRMED,
        gap_start_utc=t0,
        gap_end_utc=now,
    )
    session.execute.side_effect = [
        _scalar_one_or_none_result(shift),
        _scalar_one_or_none_result(short_fill),
        MagicMock(),  # delete_shifts_by_ids
    ]
    _, _, expired_fill = await auto_vacate_unconfirmed_noshow(
        session=session,
        rotation_id=rid,
        shift_id=shift.id,
        curr_time=now,
    )
    assert expired_fill.status is RotationFillStatus.EXPIRED
    assert expired_fill.shift_id is None
    assert expired_fill.gap_start_utc == t0


async def test_select_user_cover_target_chain_prefers_active_else_earliest_upcoming() -> None:
    rid = uuid4()
    team_id = uuid4()
    slot_a = uuid4()
    slot_b = uuid4()
    now = datetime(2026, 12, 17, 10, 10, tzinfo=UTC)
    horizon = now + timedelta(hours=24)

    upcoming_row = SimpleNamespace(
        id=uuid4(),
        slot_id=slot_a,
        start_utc=datetime(2026, 12, 17, 12, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 17, 14, 0, tzinfo=UTC),
        slot_name="Main",
        team_id=team_id,
        team_name="Team 1",
    )
    active_row_1 = SimpleNamespace(
        id=uuid4(),
        slot_id=slot_b,
        start_utc=datetime(2026, 12, 17, 10, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 17, 11, 0, tzinfo=UTC),
        slot_name="Sub",
        team_id=team_id,
        team_name="Team 1",
    )
    active_row_2 = SimpleNamespace(
        id=uuid4(),
        slot_id=slot_b,
        start_utc=datetime(2026, 12, 17, 11, 0, tzinfo=UTC),
        end_utc=datetime(2026, 12, 17, 12, 0, tzinfo=UTC),
        slot_name="Sub",
        team_id=team_id,
        team_name="Team 1",
    )

    session = _mock_session()
    session.execute.return_value = _all_rows_result([active_row_1, active_row_2, upcoming_row])

    chain = await select_user_cover_target_chain(
        session=session,
        rotation_id=rid,
        user_id=222,
        curr_time=now,
        horizon_end_utc=horizon,
    )
    assert chain is not None
    assert chain.is_active is True
    assert chain.slot_id == slot_b
    assert chain.chain_start_utc == datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    assert chain.chain_end_utc == datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    assert chain.shift_ids == (active_row_1.id, active_row_2.id)


async def test_release_shift_chain_for_cover_trims_and_deletes_with_opt_out() -> None:
    rid = uuid4()
    slot_id = uuid4()
    t0 = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    cutoff = t0 + timedelta(hours=1)
    t_end = t0 + timedelta(hours=3)
    now = datetime(2026, 12, 17, 9, 30, tzinfo=UTC)

    shift_trim = _make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=t0,
        end_utc=cutoff + timedelta(hours=1),
    )
    shift_del = _make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=cutoff + timedelta(hours=1),
        end_utc=t_end,
        checkin_message_id=444001,
    )

    session = _mock_session()
    session.execute.side_effect = [
        _scalars_all_result([shift_trim, shift_del]),
        _all_rows_result([SimpleNamespace(id=uuid4(), prompt_message_id=444002)]),  # cancel_active_fill_requests
        MagicMock(),  # trim update
        MagicMock(),  # delete_shifts_by_ids
        MagicMock(),  # insert_rotation_opt_out
    ]

    superseded, cancelled_prompts = await release_shift_chain_for_cover(
        session=session,
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        effective_cutoff_utc=cutoff,
        chain_start_utc=t0,
        chain_end_utc=t_end,
        curr_time=now,
    )
    assert superseded == (444001,)
    assert cancelled_prompts == (444002,)


async def test_prepare_seeking_fill_tail_handles_noop_and_seeking_fill_trim() -> None:
    rid = uuid4()
    slot_id = uuid4()
    t0 = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    now = t0 + timedelta(minutes=5)

    # When tail_cutoff_utc >= chain_end_utc, trim_and_delete_user_slot_shifts short-circuits cleanly.
    session = _mock_session()
    session.execute.side_effect = [MagicMock()]  # insert_rotation_opt_out only
    noop_prep = await prepare_seeking_fill_tail_and_opt_out(
        session=session,
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        opt_out_start_utc=now,
        chain_end_utc=t0 + timedelta(minutes=30),
        tail_cutoff_utc=t0 + timedelta(minutes=30),
        reason=RotationOptOutReason.COVER_REQUESTED,
        curr_time=now,
    )
    assert noop_prep.deleted_shift_ids == ()
    assert noop_prep.trimmed_shift_id is None
    assert noop_prep.cancelled_fill_prompt_message_ids == ()

    # When trimming an existing SEEKING_FILL shift, its status resets and linked fill request cancels.
    seeking_shift = _make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=t0,
        end_utc=t0 + timedelta(hours=2),
        checkin_status=RotationCheckinStatus.SEEKING_FILL,
    )
    session.execute.side_effect = [
        MagicMock(),  # insert_rotation_opt_out
        _scalars_all_result([seeking_shift]),  # shifts query
        _all_rows_result([SimpleNamespace(id=uuid4(), prompt_message_id=888111)]),  # cancel_active_fill_requests
        MagicMock(),  # apply_shift_updates
    ]
    seeking_prep = await prepare_seeking_fill_tail_and_opt_out(
        session=session,
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        opt_out_start_utc=now,
        chain_end_utc=t0 + timedelta(hours=2),
        tail_cutoff_utc=t0 + timedelta(minutes=30),
        reason=RotationOptOutReason.CHECKIN_UNCONFIRMED,
        curr_time=now,
    )
    assert seeking_prep.trimmed_shift_id == seeking_shift.id
    assert seeking_prep.cancelled_fill_prompt_message_ids == (888111,)


async def test_finalize_seeking_fill_preserves_source_cancels_overlapped_fills_and_caps_18h() -> None:
    rid = uuid4()
    slot_id = uuid4()
    t0 = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    now = t0 + timedelta(minutes=5)

    # Shift extending past 18h is start-trimmed rather than deleted, and MANUAL source is preserved.
    existing_shift = _make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=t0,
        end_utc=t0 + timedelta(hours=19),
        checkin_status=RotationCheckinStatus.CONFIRMED,
        source=RotationShiftSource.MANUAL,
    )
    overlapped_open_fill = _make_fill_request(
        rotation_id=rid,
        slot_id=slot_id,
        shift_id=None,
        reason=RotationFillReason.SLOT_VACATED,
        gap_start_utc=t0,
        gap_end_utc=t0 + timedelta(hours=1),
        prompt_message_id=999111,
    )
    session = _mock_session()
    session.scalars.return_value = _scalars_direct_result([overlapped_open_fill])
    session.execute.side_effect = [
        _scalar_one_or_none_result(None),  # next other-user shift start
        _scalars_all_result([existing_shift]),  # overlapping shifts of user_id
        _all_rows_result([]),  # cancel_active_fill_requests for trimmed shift
        MagicMock(),  # apply_shift_updates (start trim to +18h)
        _all_rows_result([SimpleNamespace(id=overlapped_open_fill.id, prompt_message_id=999111)]),
    ]

    seeking_shift, fill_request, sup_ids, cancelled_prompts = await finalize_seeking_fill_shift_and_request(
        session=session,
        rotation_id=rid,
        server_id=111,
        slot_id=slot_id,
        user_id=222,
        seeking_start_utc=t0,
        max_end_utc=t0 + timedelta(hours=20),
        requested_by_user_id=222,
        reason=RotationFillReason.COVER_REQUESTED,
        curr_time=now,
    )
    assert seeking_shift.source is RotationShiftSource.MANUAL
    assert seeking_shift.checkin_status is RotationCheckinStatus.SEEKING_FILL
    assert seeking_shift.end_utc == t0 + timedelta(hours=18)
    assert fill_request.shift_id == seeking_shift.id
    assert fill_request.gap_end_utc == t0 + timedelta(hours=18)
    assert sup_ids == ()
    assert cancelled_prompts == (999111,)


async def test_create_open_slot_fill_request_merges_multiple_bridged_requests() -> None:
    rid = uuid4()
    slot_id = uuid4()
    t0 = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    left_req = _make_fill_request(
        rotation_id=rid,
        slot_id=slot_id,
        shift_id=None,
        reason=RotationFillReason.SLOT_VACATED,
        gap_start_utc=t0,
        gap_end_utc=t0 + timedelta(hours=2),
        pinged_user_ids=[10, 20],
        prompt_message_id=1001,
    )
    right_req = _make_fill_request(
        rotation_id=rid,
        slot_id=slot_id,
        shift_id=None,
        reason=RotationFillReason.CHECKIN_DECLINED,
        gap_start_utc=t0 + timedelta(hours=3),
        gap_end_utc=t0 + timedelta(hours=5),
        pinged_user_ids=[20, 30],
        prompt_message_id=1002,
    )

    session = _mock_session()
    session.execute.side_effect = [
        _scalars_all_result([left_req, right_req]),
        _all_rows_result([SimpleNamespace(id=right_req.id, prompt_message_id=1002)]),
    ]

    updated, coalesced, cancelled_prompts = await create_open_slot_fill_request(
        session=session,
        rotation_id=rid,
        slot_id=slot_id,
        gap_start_utc=t0 + timedelta(hours=2),
        gap_end_utc=t0 + timedelta(hours=3),
        reason=RotationFillReason.SLOT_VACATED,
        requested_by_user_id=None,
        curr_time=t0,
    )
    assert coalesced is True
    assert updated.id == left_req.id
    assert updated.gap_start_utc == t0
    assert updated.gap_end_utc == t0 + timedelta(hours=5)
    assert updated.pinged_user_ids == [10, 20, 30]
    assert cancelled_prompts == (1002,)


async def test_record_fill_escalation_batch_handles_exhaustion_and_same_prompt() -> None:
    rid = uuid4()
    t0 = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    fill = _make_fill_request(
        rotation_id=rid,
        gap_start_utc=t0,
        gap_end_utc=t0 + timedelta(hours=2),
        pinged_user_ids=[10, 20],
        prompt_message_id=5001,
    )
    session = _mock_session()
    session.execute.return_value = _scalar_one_or_none_result(fill)

    # New card replaces 5001 -> returns 5001 as previous_prompt_message_id.
    updated, prev_msg_id = await record_fill_escalation_batch(
        session=session,
        rotation_id=rid,
        fill_request_id=fill.id,
        pinged_user_ids=[20, 30, 40],
        prompt_message_id=5002,
        next_escalation_at=t0 + timedelta(minutes=5),
        curr_time=t0,
    )
    assert prev_msg_id == 5001
    assert updated.prompt_message_id == 5002
    assert updated.pinged_user_ids == [10, 20, 30, 40]

    # Exhaustion update (prompt_message_id=None) keeps 5002 intact and returns None.
    exhausted, prev_none = await record_fill_escalation_batch(
        session=session,
        rotation_id=rid,
        fill_request_id=fill.id,
        pinged_user_ids=[],
        prompt_message_id=None,
        next_escalation_at=None,
        curr_time=t0 + timedelta(minutes=5),
    )
    assert prev_none is None
    assert exhausted.prompt_message_id == 5002
    assert exhausted.next_escalation_at is None

    # Idempotent retry with same prompt_message_id does not return itself for deletion.
    same, prev_same = await record_fill_escalation_batch(
        session=session,
        rotation_id=rid,
        fill_request_id=fill.id,
        pinged_user_ids=[],
        prompt_message_id=5002,
        next_escalation_at=None,
        curr_time=t0 + timedelta(minutes=5),
    )
    assert prev_same is None
    assert same.prompt_message_id == 5002

    fill.status = RotationFillStatus.FILLED
    with pytest.raises(RotationFillRequestStateError):
        await record_fill_escalation_batch(
            session=session,
            rotation_id=rid,
            fill_request_id=fill.id,
            pinged_user_ids=[50],
            prompt_message_id=5003,
            next_escalation_at=None,
            curr_time=t0,
        )

    session.execute.return_value = _scalar_one_or_none_result(None)
    with pytest.raises(RotationFillRequestNotFoundError):
        await record_fill_escalation_batch(
            session=session,
            rotation_id=rid,
            fill_request_id=uuid4(),
            pinged_user_ids=[],
            prompt_message_id=5004,
            next_escalation_at=None,
            curr_time=t0,
        )


async def test_keep_and_drop_seeking_fill_shift() -> None:
    rid = uuid4()
    slot_id = uuid4()
    t0 = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    now = t0 + timedelta(minutes=10)

    shift = _make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=t0,
        end_utc=t0 + timedelta(hours=2),
        checkin_status=RotationCheckinStatus.SEEKING_FILL,
        checkin_message_id=5555,
    )
    fill = _make_fill_request(
        rotation_id=rid,
        slot_id=slot_id,
        shift_id=shift.id,
        gap_start_utc=t0,
        gap_end_utc=t0 + timedelta(hours=2),
        prompt_message_id=6001,
    )
    opt_out_delete = RotationOptOut(
        id=uuid4(),
        rotation_id=rid,
        user_id=222,
        start_utc=t0,
        end_utc=t0 + timedelta(hours=2),
        reason=RotationOptOutReason.COVER_REQUESTED,
    )
    opt_out_trim = RotationOptOut(
        id=uuid4(),
        rotation_id=rid,
        user_id=222,
        start_utc=t0 - timedelta(hours=1),
        end_utc=t0 + timedelta(hours=1),
        reason=RotationOptOutReason.CHECKIN_UNCONFIRMED,
    )

    session = _mock_session()
    session.execute.side_effect = [
        _scalar_one_or_none_result(fill),
        _scalar_one_or_none_result(shift),
        _scalars_all_result([opt_out_delete, opt_out_trim]),
        MagicMock(),  # delete opt_out_delete
    ]
    kept_shift, prompt_id, cleared = await keep_seeking_fill_shift(
        session=session,
        rotation_id=rid,
        fill_request_id=fill.id,
        user_id=222,
        curr_time=now,
    )
    assert kept_shift.checkin_status is RotationCheckinStatus.CONFIRMED
    assert fill.status is RotationFillStatus.CANCELLED
    assert prompt_id == 6001
    assert cleared == 2
    assert opt_out_trim.end_utc == t0

    # Active drop trims shift to curr_time AND resets checkin_status to NOT_REQUIRED.
    shift.checkin_status = RotationCheckinStatus.SEEKING_FILL
    fill2 = _make_fill_request(
        rotation_id=rid,
        slot_id=slot_id,
        shift_id=shift.id,
        gap_start_utc=t0,
        gap_end_utc=t0 + timedelta(hours=2),
        prompt_message_id=6002,
    )
    session.execute.side_effect = [
        _scalar_one_or_none_result(fill2),
        _scalar_one_or_none_result(shift),
        MagicMock(),  # insert_rotation_opt_out
    ]
    dropped = await drop_seeking_fill_shift(
        session=session,
        rotation_id=rid,
        fill_request_id=fill2.id,
        curr_time=now,
    )
    assert dropped.slot_id == slot_id
    assert dropped.user_id == 222
    assert dropped.fill_request_closed is False
    assert dropped.fill_request.shift_id is None
    assert dropped.fill_request.gap_start_utc == now
    assert shift.end_utc == now
    assert shift.checkin_status is RotationCheckinStatus.NOT_REQUIRED
    assert shift.checkin_message_id is None
    assert dropped.prompt_message_id == 6002

    # Future drop deletes shift and marks fill EXPIRED if gap_end <= curr_time.
    future_shift = _make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=now + timedelta(minutes=5),
        end_utc=now + timedelta(hours=1),
        checkin_status=RotationCheckinStatus.SEEKING_FILL,
    )
    fill3 = _make_fill_request(
        rotation_id=rid,
        slot_id=slot_id,
        shift_id=future_shift.id,
        gap_start_utc=t0,
        gap_end_utc=now,
        prompt_message_id=6003,
    )
    session.execute.side_effect = [
        _scalar_one_or_none_result(fill3),
        _scalar_one_or_none_result(future_shift),
        MagicMock(),  # insert_rotation_opt_out
        MagicMock(),  # delete_shifts_by_ids
    ]
    dropped_future = await drop_seeking_fill_shift(
        session=session,
        rotation_id=rid,
        fill_request_id=fill3.id,
        curr_time=now,
    )
    assert dropped_future.fill_request_closed is True
    assert dropped_future.fill_request.status is RotationFillStatus.EXPIRED


async def test_claim_rotation_gap_full_partial_sliver_and_prior_chain_18h(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rid = uuid4()
    slot_id = uuid4()
    t0 = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    now = t0
    rotation = SimpleNamespace(
        id=rid,
        server_id=111,
        status=RotationStatus.RUNNING,
        horizon_end_utc=t0 + timedelta(hours=24),
    )

    seeking_shift = _make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=t0,
        end_utc=t0 + timedelta(hours=4),
        checkin_status=RotationCheckinStatus.SEEKING_FILL,
        checkin_message_id=7000,
    )
    fill = _make_fill_request(
        rotation_id=rid,
        slot_id=slot_id,
        shift_id=seeking_shift.id,
        gap_start_utc=t0,
        gap_end_utc=t0 + timedelta(hours=4),
        prompt_message_id=7001,
    )

    # 1. Self-claim guard.
    session = _mock_session()
    session.execute.side_effect = [
        _scalar_one_or_none_result(fill),
        _scalar_one_or_none_result(seeking_shift),
    ]
    with pytest.raises(RotationClaimSelfShiftError):
        await claim_rotation_gap(
            session=session,
            rotation=rotation,
            user_id=222,
            slot_id=slot_id,
            fill_request_id=fill.id,
            target_gap_start_utc=None,
            requested_duration_seconds=None,
            is_full=True,
            curr_time=now,
        )

    # 2. Overlap conflict guard.
    monkeypatch.setattr(
        "data.rotation.executors.fills.claim.select_user_shift_overlap_conflict",
        AsyncMock(
            return_value=SimpleNamespace(
                rotation_id=uuid4(),
                alias="other",
                team_name="Team 1",
                slot_name="Main",
                start_utc=t0,
                end_utc=t0 + timedelta(hours=2),
            )
        ),
    )
    session.execute.side_effect = [
        _scalar_one_or_none_result(fill),
        _scalar_one_or_none_result(seeking_shift),
    ]
    with pytest.raises(RotationShiftOverlapError):
        await claim_rotation_gap(
            session=session,
            rotation=rotation,
            user_id=333,
            slot_id=slot_id,
            fill_request_id=fill.id,
            target_gap_start_utc=None,
            requested_duration_seconds=None,
            is_full=True,
            curr_time=now,
        )

    # 3. Full claim suppresses following pending/pinged shift when prior+claim+following <= 18h,
    #    and does NOT suppress when prior chain pushes total > 18h.
    monkeypatch.setattr(
        "data.rotation.executors.fills.claim.select_user_shift_overlap_conflict",
        AsyncMock(return_value=None),
    )
    following_shift = _make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=333,
        start_utc=t0 + timedelta(hours=4),
        end_utc=t0 + timedelta(hours=6),
        checkin_status=RotationCheckinStatus.PINGED,
        checkin_message_id=7002,
    )
    long_prior_shift = _make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=333,
        start_utc=t0 - timedelta(hours=13),
        end_utc=t0,
        checkin_status=RotationCheckinStatus.CONFIRMED,
    )
    session.execute.side_effect = [
        _scalar_one_or_none_result(fill),
        _scalar_one_or_none_result(seeking_shift),
        MagicMock(),  # insert_rotation_opt_out
        MagicMock(),  # delete_shifts_by_ids
        _scalars_all_result([following_shift]),  # following shift query
        _scalars_all_result([long_prior_shift]),  # prior shift query (total = 19h > 18h)
    ]
    claimed_over_18h = await claim_rotation_gap(
        session=session,
        rotation=rotation,
        user_id=333,
        slot_id=slot_id,
        fill_request_id=fill.id,
        target_gap_start_utc=None,
        requested_duration_seconds=None,
        is_full=True,
        curr_time=now,
    )
    assert claimed_over_18h.shift.source is RotationShiftSource.FILL
    assert claimed_over_18h.superseded_checkin_message_ids == ()

    # Now with no prior shift (total = 6h <= 18h), following PINGED shift is suppressed.
    fill_ok = _make_fill_request(
        rotation_id=rid,
        slot_id=slot_id,
        shift_id=seeking_shift.id,
        gap_start_utc=t0,
        gap_end_utc=t0 + timedelta(hours=4),
        prompt_message_id=7001,
    )
    session.execute.side_effect = [
        _scalar_one_or_none_result(fill_ok),
        _scalar_one_or_none_result(seeking_shift),
        MagicMock(),  # insert_rotation_opt_out
        MagicMock(),  # delete_shifts_by_ids
        _scalars_all_result([following_shift]),  # following shift query
        _scalars_all_result([]),  # prior shift query
        MagicMock(),  # update following shift to NOT_REQUIRED
    ]
    claimed = await claim_rotation_gap(
        session=session,
        rotation=rotation,
        user_id=333,
        slot_id=slot_id,
        fill_request_id=fill_ok.id,
        target_gap_start_utc=None,
        requested_duration_seconds=None,
        is_full=True,
        curr_time=now,
    )
    assert claimed.fill_request_closed is True
    assert claimed.superseded_checkin_message_ids == (7002,)

    # 4. Partial claim on an active seeking_fill shift trims the shift prefix and resets its
    #    check-in status to NOT_REQUIRED, while closing the fill request (>= ceil_30m(now + 15m)).
    active_seeking = _make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=222,
        start_utc=t0,
        end_utc=t0 + timedelta(hours=4),
        checkin_status=RotationCheckinStatus.SEEKING_FILL,
        checkin_message_id=7010,
    )
    active_fill = _make_fill_request(
        rotation_id=rid,
        slot_id=slot_id,
        shift_id=active_seeking.id,
        gap_start_utc=t0,
        gap_end_utc=t0 + timedelta(hours=4),
    )
    claim_now = t0 + timedelta(minutes=10)
    session.execute.side_effect = [
        _scalar_one_or_none_result(active_fill),
        _scalar_one_or_none_result(active_seeking),
        MagicMock(),  # insert_rotation_opt_out
        _scalars_all_result([]),  # following shift query
    ]
    partial = await claim_rotation_gap(
        session=session,
        rotation=rotation,
        user_id=333,
        slot_id=slot_id,
        fill_request_id=active_fill.id,
        target_gap_start_utc=None,
        requested_duration_seconds=3600,
        is_full=False,
        curr_time=claim_now,
    )
    assert active_seeking.end_utc == claim_now
    assert active_seeking.checkin_status is RotationCheckinStatus.NOT_REQUIRED
    assert active_seeking.checkin_message_id is None
    assert partial.claim_end_utc == t0 + timedelta(hours=1)
    assert partial.fill_request_closed is True


async def test_claim_rotation_gap_sticky_resolution_and_open_fill_clamping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rid = uuid4()
    slot_id = uuid4()
    t0 = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    now = t0 + timedelta(minutes=5)
    rotation = SimpleNamespace(
        id=rid,
        server_id=111,
        status=RotationStatus.RUNNING,
        horizon_end_utc=t0 + timedelta(hours=24),
    )
    monkeypatch.setattr(
        "data.rotation.executors.fills.claim.select_user_shift_overlap_conflict",
        AsyncMock(return_value=None),
    )

    # Sticky-board click with slightly stale target_gap_start_utc < curr_time resolves open gap.
    later_shift = _make_shift(
        rotation_id=rid,
        slot_id=slot_id,
        user_id=444,
        start_utc=t0 + timedelta(hours=2),
        end_utc=t0 + timedelta(hours=4),
    )
    session = _mock_session()
    session.execute.side_effect = [
        _scalars_all_result([later_shift]),  # slot shifts
        _scalar_one_or_none_result(None),  # open_fill_stmt
        _scalars_all_result([]),  # following shift query
    ]
    sticky_claimed = await claim_rotation_gap(
        session=session,
        rotation=rotation,
        user_id=333,
        slot_id=slot_id,
        fill_request_id=None,
        target_gap_start_utc=t0,
        requested_duration_seconds=None,
        is_full=True,
        curr_time=now,
    )
    assert sticky_claimed.claim_start_utc == now
    assert sticky_claimed.claim_end_utc == t0 + timedelta(hours=2)

    # Open-slot fill-card claim clamps live_end to a later recomputed shift.
    open_fill = _make_fill_request(
        rotation_id=rid,
        slot_id=slot_id,
        shift_id=None,
        reason=RotationFillReason.SLOT_VACATED,
        gap_start_utc=t0,
        gap_end_utc=t0 + timedelta(hours=5),
    )
    session.execute.side_effect = [
        _scalar_one_or_none_result(open_fill),
        _scalars_all_result([later_shift]),  # overlap_stmt inside _resolve_claim_target
        _scalars_all_result([later_shift]),  # following shift query
        _scalars_all_result([]),  # prior shift query
    ]
    clamped = await claim_rotation_gap(
        session=session,
        rotation=rotation,
        user_id=333,
        slot_id=slot_id,
        fill_request_id=open_fill.id,
        target_gap_start_utc=None,
        requested_duration_seconds=None,
        is_full=True,
        curr_time=now,
    )
    assert clamped.claim_end_utc == t0 + timedelta(hours=2)
    assert clamped.fill_request_closed is True


async def test_claim_rotation_gap_unavailable_when_outside_lead_window() -> None:
    rid = uuid4()
    slot_id = uuid4()
    now = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    rotation = SimpleNamespace(
        id=rid,
        server_id=111,
        status=RotationStatus.RUNNING,
        horizon_end_utc=now + timedelta(hours=24),
    )
    future_fill = _make_fill_request(
        rotation_id=rid,
        slot_id=slot_id,
        gap_start_utc=now + timedelta(minutes=20),
        gap_end_utc=now + timedelta(hours=2),
    )
    session = _mock_session()
    session.execute.return_value = _scalar_one_or_none_result(future_fill)

    with pytest.raises(RotationClaimGapUnavailableError):
        await claim_rotation_gap(
            session=session,
            rotation=rotation,
            user_id=333,
            slot_id=slot_id,
            fill_request_id=future_fill.id,
            target_gap_start_utc=None,
            requested_duration_seconds=None,
            is_full=True,
            curr_time=now,
        )
