import dataclasses
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from data import client
from data.common.errors import RotationStatusConflictError
from data.rotation import cache as rotation_cache
from data.rotation.constants import (
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationOptOutReason,
    RotationStatus,
)
from data.rotation.executors import (
    common as common_executors,
)
from data.rotation.executors import (
    rotations as rotation_executors,
)
from data.rotation.mutations.checkins import (
    auto_vacate_unconfirmed_noshow,
    confirm_shift_checkin,
    decline_shift_checkin,
    mark_shift_checkin_pinged,
)
from data.rotation.mutations.fills import (
    claim_rotation_gap,
    create_open_slot_fill_request,
    drop_seeking_fill_shift,
    finalize_seeking_fill_shift_and_request,
    keep_seeking_fill_shift,
    prepare_seeking_fill_tail_and_opt_out,
    record_fill_escalation_batch,
    release_shift_chain_for_cover,
)
from data.rotation.queries import get_user_cover_target_chain
from data.rotation.types import (
    AutoVacateUnconfirmedNoShowResult,
    ClaimedRotationGapData,
    ClaimRotationGapResult,
    ConfirmShiftCheckinResult,
    CreateOpenSlotFillRequestResult,
    DeclinedShiftCheckinData,
    DeclineShiftCheckinResult,
    DroppedSeekingFillShiftData,
    DropSeekingFillShiftResult,
    FinalizeSeekingFillResult,
    KeepSeekingFillShiftResult,
    MarkShiftCheckinPingedResult,
    PreparedSeekingFillTailData,
    PrepareSeekingFillTailResult,
    RecordFillEscalationBatchResult,
    ReleaseShiftChainForCoverResult,
    UserCoverTargetChain,
)
from data.rotation.validators import (
    ClaimRotationGapInput,
    CreateOpenSlotFillRequestInput,
    FinalizeSeekingFillInput,
    PrepareSeekingFillTailInput,
)


class _FakeSession:
    def __init__(self) -> None:
        self.events: list[tuple[str, object | None]] = []
        self.expire_all = MagicMock(side_effect=lambda: self.events.append(("expire_all", None)))
        self.expunge = MagicMock(side_effect=lambda obj: self.events.append(("expunge", obj)))
        self.flush = AsyncMock()


@pytest.fixture(autouse=True)
def _fake_client(monkeypatch: pytest.MonkeyPatch) -> _FakeSession:
    rotation_cache.clear_rotation_channel_cache()
    fake_session = _FakeSession()

    @asynccontextmanager
    async def _fake_session_ctx() -> AsyncIterator[_FakeSession]:
        yield fake_session

    monkeypatch.setattr(client, "get_session", _fake_session_ctx)
    monkeypatch.setattr(client, "get_transaction", _fake_session_ctx)
    return fake_session


def _running_rotation(*, rotation_id=None, slot_id=None, server_id: int = 111) -> SimpleNamespace:
    slot = SimpleNamespace(id=slot_id or uuid4(), name="Main")
    team = SimpleNamespace(id=uuid4(), name="Team 1", slots=[slot])
    return SimpleNamespace(
        id=rotation_id or uuid4(),
        server_id=server_id,
        channel_id=555,
        alias="rot1",
        status=RotationStatus.RUNNING,
        teams=[team],
    )


def _assert_expunged_before_expire_all(fake_session: _FakeSession, expected_objs: tuple[object, ...]) -> None:
    expire_indices = [idx for idx, (kind, _) in enumerate(fake_session.events) if kind == "expire_all"]
    assert expire_indices, "expected touch_and_reload_rotation to call expire_all"
    last_expire_idx = expire_indices[-1]
    expunged_before = [
        obj for idx, (kind, obj) in enumerate(fake_session.events) if kind == "expunge" and idx < last_expire_idx
    ]
    for expected in expected_objs:
        assert expected in expunged_before


async def test_checkin_handlers_return_none_when_missing_and_wrap_results(
    monkeypatch: pytest.MonkeyPatch,
    _fake_client: _FakeSession,
) -> None:
    rid = uuid4()
    shift_id = uuid4()
    t0 = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    rot = _running_rotation(rotation_id=rid)

    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=None))
    assert (
        await mark_shift_checkin_pinged(
            rotation_id=rid,
            server_id=111,
            shift_id=shift_id,
            checkin_message_id=999,
            curr_time=t0,
        )
        is None
    )

    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=rot))
    monkeypatch.setattr(common_executors, "touch_rotation_updated_at", AsyncMock())
    monkeypatch.setattr(rotation_executors, "select_rotation", AsyncMock(return_value=rot))

    fake_shift = SimpleNamespace(id=shift_id, checkin_status=RotationCheckinStatus.PINGED)
    monkeypatch.setattr(
        "data.rotation.executors.checkins.mark_shift_checkin_pinged",
        AsyncMock(return_value=fake_shift),
    )
    _fake_client.events.clear()
    ping_res = await mark_shift_checkin_pinged(
        rotation_id=rid,
        server_id=111,
        shift_id=shift_id,
        checkin_message_id=999,
        curr_time=t0,
    )
    assert isinstance(ping_res, MarkShiftCheckinPingedResult)
    _assert_expunged_before_expire_all(_fake_client, (fake_shift,))

    monkeypatch.setattr(
        "data.rotation.executors.checkins.confirm_shift_checkin",
        AsyncMock(return_value=(fake_shift, 999)),
    )
    _fake_client.events.clear()
    confirm_res = await confirm_shift_checkin(
        rotation_id=rid,
        server_id=111,
        shift_id=shift_id,
        user_id=222,
        curr_time=t0,
    )
    assert isinstance(confirm_res, ConfirmShiftCheckinResult)
    assert confirm_res.checkin_message_id == 999
    _assert_expunged_before_expire_all(_fake_client, (fake_shift,))

    slot_id = rot.teams[0].slots[0].id
    monkeypatch.setattr(
        "data.rotation.executors.checkins.decline_shift_checkin",
        AsyncMock(
            return_value=DeclinedShiftCheckinData(
                slot_id=slot_id,
                chain_start_utc=t0,
                chain_end_utc=t0 + timedelta(hours=2),
                deleted_shift_ids=(shift_id,),
                checkin_message_id=999,
                superseded_checkin_message_ids=(998,),
                cancelled_fill_prompt_message_ids=(997,),
            )
        ),
    )
    decline_res = await decline_shift_checkin(
        rotation_id=rid,
        server_id=111,
        shift_id=shift_id,
        user_id=222,
        curr_time=t0,
    )
    assert isinstance(decline_res, DeclineShiftCheckinResult)
    assert decline_res.deleted_shift_ids == (shift_id,)
    assert decline_res.superseded_checkin_message_ids == (998,)
    assert decline_res.cancelled_fill_prompt_message_ids == (997,)

    fake_fill = SimpleNamespace(id=uuid4(), status=RotationFillStatus.ACTIVE)
    monkeypatch.setattr(
        "data.rotation.executors.checkins.auto_vacate_unconfirmed_noshow",
        AsyncMock(return_value=(slot_id, 222, fake_fill)),
    )
    _fake_client.events.clear()
    noshow_res = await auto_vacate_unconfirmed_noshow(
        rotation_id=rid,
        server_id=111,
        shift_id=shift_id,
        curr_time=t0,
    )
    assert isinstance(noshow_res, AutoVacateUnconfirmedNoShowResult)
    _assert_expunged_before_expire_all(_fake_client, (fake_fill,))


async def test_fill_and_cover_handlers_enforce_running_status_and_wrap_results(
    monkeypatch: pytest.MonkeyPatch,
    _fake_client: _FakeSession,
) -> None:
    rid = uuid4()
    slot_id = uuid4()
    t0 = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    stopped_rot = _running_rotation(rotation_id=rid, slot_id=slot_id)
    stopped_rot.status = RotationStatus.STOPPED

    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=stopped_rot))
    with pytest.raises(RotationStatusConflictError):
        await release_shift_chain_for_cover(
            rotation_id=rid,
            server_id=111,
            slot_id=slot_id,
            user_id=222,
            effective_cutoff_utc=t0,
            chain_start_utc=t0,
            chain_end_utc=t0 + timedelta(hours=2),
            curr_time=t0,
        )

    with pytest.raises(RotationStatusConflictError):
        await record_fill_escalation_batch(
            rotation_id=rid,
            server_id=111,
            fill_request_id=uuid4(),
            pinged_user_ids=(),
            prompt_message_id=None,
            next_escalation_at=None,
            curr_time=t0,
        )

    running_rot = _running_rotation(rotation_id=rid, slot_id=slot_id)
    monkeypatch.setattr(common_executors, "lock_rotation_for_update", AsyncMock(return_value=running_rot))
    monkeypatch.setattr(common_executors, "touch_rotation_updated_at", AsyncMock())
    monkeypatch.setattr(rotation_executors, "select_rotation", AsyncMock(return_value=running_rot))

    monkeypatch.setattr(
        "data.rotation.executors.fills.cover.release_shift_chain_for_cover",
        AsyncMock(return_value=((101,), (202,))),
    )
    rel_res = await release_shift_chain_for_cover(
        rotation_id=rid,
        server_id=111,
        slot_id=slot_id,
        user_id=222,
        effective_cutoff_utc=t0,
        chain_start_utc=t0,
        chain_end_utc=t0 + timedelta(hours=2),
        curr_time=t0,
    )
    assert isinstance(rel_res, ReleaseShiftChainForCoverResult)
    assert rel_res.superseded_checkin_message_ids == (101,)
    assert rel_res.cancelled_fill_prompt_message_ids == (202,)

    monkeypatch.setattr(
        "data.rotation.executors.fills.cover.prepare_seeking_fill_tail_and_opt_out",
        AsyncMock(return_value=PreparedSeekingFillTailData(cancelled_fill_prompt_message_ids=(303,))),
    )
    prep_res = await prepare_seeking_fill_tail_and_opt_out(
        rotation_id=rid,
        server_id=111,
        slot_id=slot_id,
        user_id=222,
        opt_out_start_utc=t0,
        chain_end_utc=t0 + timedelta(hours=2),
        tail_cutoff_utc=t0 + timedelta(minutes=30),
        reason=RotationOptOutReason.COVER_REQUESTED,
        curr_time=t0,
    )
    assert isinstance(prep_res, PrepareSeekingFillTailResult)
    assert prep_res.cancelled_fill_prompt_message_ids == (303,)

    fake_shift = SimpleNamespace(id=uuid4())
    fake_fill = SimpleNamespace(id=uuid4())
    monkeypatch.setattr(
        "data.rotation.executors.fills.cover.finalize_seeking_fill_shift_and_request",
        AsyncMock(return_value=(fake_shift, fake_fill, (401,), (402,))),
    )
    _fake_client.events.clear()
    fin_res = await finalize_seeking_fill_shift_and_request(
        rotation_id=rid,
        server_id=111,
        slot_id=slot_id,
        user_id=222,
        seeking_start_utc=t0,
        max_end_utc=t0 + timedelta(hours=2),
        requested_by_user_id=222,
        reason=RotationFillReason.COVER_REQUESTED,
        curr_time=t0,
    )
    assert isinstance(fin_res, FinalizeSeekingFillResult)
    assert fin_res.superseded_checkin_message_ids == (401,)
    assert fin_res.cancelled_fill_prompt_message_ids == (402,)
    _assert_expunged_before_expire_all(_fake_client, (fake_shift, fake_fill))

    monkeypatch.setattr(
        "data.rotation.executors.fills.requests.create_open_slot_fill_request",
        AsyncMock(return_value=(fake_fill, False, ())),
    )
    _fake_client.events.clear()
    open_res = await create_open_slot_fill_request(
        rotation_id=rid,
        server_id=111,
        slot_id=slot_id,
        gap_start_utc=t0,
        gap_end_utc=t0 + timedelta(hours=2),
        reason=RotationFillReason.SLOT_VACATED,
        requested_by_user_id=None,
        curr_time=t0,
    )
    assert isinstance(open_res, CreateOpenSlotFillRequestResult)
    assert open_res.coalesced is False
    _assert_expunged_before_expire_all(_fake_client, (fake_fill,))

    monkeypatch.setattr(
        "data.rotation.executors.fills.requests.record_fill_escalation_batch",
        AsyncMock(return_value=(fake_fill, 500)),
    )
    _fake_client.events.clear()
    esc_res = await record_fill_escalation_batch(
        rotation_id=rid,
        server_id=111,
        fill_request_id=fake_fill.id,
        pinged_user_ids=(333,),
        prompt_message_id=501,
        next_escalation_at=t0 + timedelta(minutes=5),
        curr_time=t0,
    )
    assert isinstance(esc_res, RecordFillEscalationBatchResult)
    assert esc_res.previous_prompt_message_id == 500
    _assert_expunged_before_expire_all(_fake_client, (fake_fill,))

    # Exhaustion batch with prompt_message_id=None is accepted.
    monkeypatch.setattr(
        "data.rotation.executors.fills.requests.record_fill_escalation_batch",
        AsyncMock(return_value=(fake_fill, None)),
    )
    exhaust_res = await record_fill_escalation_batch(
        rotation_id=rid,
        server_id=111,
        fill_request_id=fake_fill.id,
        pinged_user_ids=(),
        prompt_message_id=None,
        next_escalation_at=None,
        curr_time=t0,
    )
    assert isinstance(exhaust_res, RecordFillEscalationBatchResult)
    assert exhaust_res.previous_prompt_message_id is None

    monkeypatch.setattr(
        "data.rotation.executors.fills.requests.keep_seeking_fill_shift",
        AsyncMock(return_value=(fake_shift, 501, 1)),
    )
    _fake_client.events.clear()
    keep_res = await keep_seeking_fill_shift(
        rotation_id=rid,
        server_id=111,
        fill_request_id=fake_fill.id,
        user_id=222,
        curr_time=t0,
    )
    assert isinstance(keep_res, KeepSeekingFillShiftResult)
    _assert_expunged_before_expire_all(_fake_client, (fake_shift,))

    monkeypatch.setattr(
        "data.rotation.executors.fills.requests.drop_seeking_fill_shift",
        AsyncMock(
            return_value=DroppedSeekingFillShiftData(
                slot_id=slot_id,
                user_id=222,
                fill_request=fake_fill,
                fill_request_closed=False,
                prompt_message_id=501,
            )
        ),
    )
    _fake_client.events.clear()
    drop_res = await drop_seeking_fill_shift(
        rotation_id=rid,
        server_id=111,
        fill_request_id=fake_fill.id,
        curr_time=t0,
    )
    assert isinstance(drop_res, DropSeekingFillShiftResult)
    _assert_expunged_before_expire_all(_fake_client, (fake_fill,))

    monkeypatch.setattr(
        "data.rotation.executors.fills.claim.claim_rotation_gap",
        AsyncMock(
            return_value=ClaimedRotationGapData(
                shift=fake_shift,
                relieved_user_id=222,
                claim_start_utc=t0,
                claim_end_utc=t0 + timedelta(hours=2),
                fill_request=fake_fill,
                fill_request_closed=True,
                prompt_message_id=501,
            )
        ),
    )
    _fake_client.events.clear()
    claim_res = await claim_rotation_gap(
        rotation_id=rid,
        server_id=111,
        user_id=333,
        slot_id=slot_id,
        fill_request_id=fake_fill.id,
        is_full=True,
        curr_time=t0,
    )
    assert isinstance(claim_res, ClaimRotationGapResult)
    assert claim_res.fill_request_closed is True
    _assert_expunged_before_expire_all(_fake_client, (fake_shift, fake_fill))


async def test_get_user_cover_target_chain_query_and_validators_and_frozen_dtos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rid = uuid4()
    slot_id = uuid4()
    t0 = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)

    monkeypatch.setattr(common_executors, "resolve_rotation_id", AsyncMock(return_value=rid))
    expected = UserCoverTargetChain(
        rotation_id=rid,
        team_id=uuid4(),
        team_name="Team 1",
        slot_id=slot_id,
        slot_name="Main",
        user_id=222,
        chain_start_utc=t0,
        chain_end_utc=t0 + timedelta(hours=2),
        is_active=True,
        shift_ids=(uuid4(),),
    )
    monkeypatch.setattr(
        "data.rotation.executors.fills.cover.select_user_cover_target_chain",
        AsyncMock(return_value=expected),
    )
    res = await get_user_cover_target_chain(
        rotation_id=rid,
        server_id=111,
        user_id=222,
        curr_time=t0,
        horizon_end_utc=t0 + timedelta(hours=24),
    )
    assert res == expected

    # ClaimRotationGapInput validation bounds.
    with pytest.raises(ValidationError):
        ClaimRotationGapInput(rotation_id=rid, server_id=111, user_id=333, slot_id=slot_id, curr_time=t0)
    with pytest.raises(ValidationError):
        ClaimRotationGapInput(
            rotation_id=rid,
            server_id=111,
            user_id=333,
            slot_id=slot_id,
            target_gap_start_utc=t0,
            is_full=False,
            curr_time=t0,
        )
    with pytest.raises(ValidationError):
        ClaimRotationGapInput(
            rotation_id=rid,
            server_id=111,
            user_id=333,
            slot_id=slot_id,
            target_gap_start_utc=t0,
            requested_duration_seconds=3600,
            is_full=True,
            curr_time=t0,
        )
    for bad_dur in (0, 900, 2700, 66600, True, "3600"):
        with pytest.raises(ValidationError):
            ClaimRotationGapInput(
                rotation_id=rid,
                server_id=111,
                user_id=333,
                slot_id=slot_id,
                target_gap_start_utc=t0,
                requested_duration_seconds=bad_dur,  # type: ignore[arg-type]
                is_full=False,
                curr_time=t0,
            )

    # Reason-domain validation on PrepareSeekingFillTailInput, FinalizeSeekingFillInput, CreateOpenSlotFillRequestInput.
    for bad_opt_out_reason in (
        RotationOptOutReason.SLOT_UNASSIGNED,
        RotationOptOutReason.SHIFT_DROPPED,
        RotationOptOutReason.CHECKIN_DECLINED,
    ):
        with pytest.raises(ValidationError):
            PrepareSeekingFillTailInput(
                rotation_id=rid,
                server_id=111,
                slot_id=slot_id,
                user_id=222,
                opt_out_start_utc=t0,
                chain_end_utc=t0 + timedelta(hours=2),
                tail_cutoff_utc=t0 + timedelta(minutes=30),
                reason=bad_opt_out_reason,
                curr_time=t0,
            )

    for bad_seeking_reason in (RotationFillReason.SLOT_VACATED, RotationFillReason.CHECKIN_DECLINED):
        with pytest.raises(ValidationError):
            FinalizeSeekingFillInput(
                rotation_id=rid,
                server_id=111,
                slot_id=slot_id,
                user_id=222,
                seeking_start_utc=t0,
                max_end_utc=t0 + timedelta(hours=2),
                reason=bad_seeking_reason,
                curr_time=t0,
            )

    for bad_open_reason in (RotationFillReason.COVER_REQUESTED, RotationFillReason.CHECKIN_UNCONFIRMED):
        with pytest.raises(ValidationError):
            CreateOpenSlotFillRequestInput(
                rotation_id=rid,
                server_id=111,
                slot_id=slot_id,
                gap_start_utc=t0,
                gap_end_utc=t0 + timedelta(hours=2),
                reason=bad_open_reason,
                curr_time=t0,
            )

    # Verify all PR 2 result and executor data dataclasses are frozen.
    rot = _running_rotation(rotation_id=rid, slot_id=slot_id)
    fake_shift = SimpleNamespace(id=uuid4())
    fake_fill = SimpleNamespace(id=uuid4())
    for obj, attr, val in (
        (expected, "user_id", 999),
        (MarkShiftCheckinPingedResult(rotation=rot, shift=fake_shift), "shift", None),  # type: ignore[arg-type]
        (
            ConfirmShiftCheckinResult(rotation=rot, shift=fake_shift, checkin_message_id=1),  # type: ignore[arg-type]
            "checkin_message_id",
            2,
        ),
        (
            DeclineShiftCheckinResult(
                rotation=rot,  # type: ignore[arg-type]
                slot_id=slot_id,
                user_id=222,
                chain_start_utc=t0,
                chain_end_utc=t0 + timedelta(hours=1),
                deleted_shift_ids=(uuid4(),),
                checkin_message_id=None,
            ),
            "user_id",
            333,
        ),
        (
            AutoVacateUnconfirmedNoShowResult(
                rotation=rot,  # type: ignore[arg-type]
                shift_id=uuid4(),
                slot_id=slot_id,
                user_id=222,
                fill_request=fake_fill,  # type: ignore[arg-type]
            ),
            "user_id",
            333,
        ),
        (
            ReleaseShiftChainForCoverResult(
                rotation=rot,  # type: ignore[arg-type]
                slot_id=slot_id,
                user_id=222,
                effective_cutoff_utc=t0,
                chain_start_utc=t0,
                chain_end_utc=t0 + timedelta(hours=1),
            ),
            "user_id",
            333,
        ),
        (
            PrepareSeekingFillTailResult(
                rotation=rot,  # type: ignore[arg-type]
                slot_id=slot_id,
                user_id=222,
                opt_out_start_utc=t0,
                chain_end_utc=t0 + timedelta(hours=1),
                tail_cutoff_utc=t0,
            ),
            "user_id",
            333,
        ),
        (
            FinalizeSeekingFillResult(rotation=rot, shift=fake_shift, fill_request=fake_fill),  # type: ignore[arg-type]
            "shift",
            None,
        ),
        (
            CreateOpenSlotFillRequestResult(rotation=rot, fill_request=fake_fill, coalesced=True),  # type: ignore[arg-type]
            "coalesced",
            False,
        ),
        (
            RecordFillEscalationBatchResult(rotation=rot, fill_request=fake_fill, previous_prompt_message_id=1),  # type: ignore[arg-type]
            "previous_prompt_message_id",
            2,
        ),
        (
            KeepSeekingFillShiftResult(
                rotation=rot,  # type: ignore[arg-type]
                shift=fake_shift,  # type: ignore[arg-type]
                fill_request_id=uuid4(),
                prompt_message_id=1,
                cleared_opt_out_count=1,
            ),
            "cleared_opt_out_count",
            0,
        ),
        (
            DropSeekingFillShiftResult(
                rotation=rot,  # type: ignore[arg-type]
                slot_id=slot_id,
                user_id=222,
                dropped_at=t0,
                fill_request=fake_fill,  # type: ignore[arg-type]
                fill_request_closed=False,
                prompt_message_id=1,
            ),
            "fill_request_closed",
            True,
        ),
        (
            DeclinedShiftCheckinData(
                slot_id=slot_id,
                chain_start_utc=t0,
                chain_end_utc=t0 + timedelta(hours=1),
                deleted_shift_ids=(uuid4(),),
                checkin_message_id=None,
            ),
            "slot_id",
            uuid4(),
        ),
        (PreparedSeekingFillTailData(), "trimmed_shift_id", uuid4()),
        (
            DroppedSeekingFillShiftData(
                slot_id=slot_id,
                user_id=222,
                fill_request=fake_fill,  # type: ignore[arg-type]
                fill_request_closed=False,
                prompt_message_id=None,
            ),
            "fill_request_closed",
            True,
        ),
        (
            ClaimedRotationGapData(
                shift=fake_shift,  # type: ignore[arg-type]
                relieved_user_id=None,
                claim_start_utc=t0,
                claim_end_utc=t0 + timedelta(hours=1),
                fill_request=None,
                fill_request_closed=False,
                prompt_message_id=None,
            ),
            "fill_request_closed",
            True,
        ),
        (
            ClaimRotationGapResult(
                rotation=rot,  # type: ignore[arg-type]
                shift=fake_shift,  # type: ignore[arg-type]
                slot_id=slot_id,
                claimer_user_id=333,
                relieved_user_id=None,
                claim_start_utc=t0,
                claim_end_utc=t0 + timedelta(hours=1),
                fill_request=None,
                fill_request_closed=False,
                prompt_message_id=None,
            ),
            "claimer_user_id",
            444,
        ),
    ):
        assert dataclasses.is_dataclass(obj)
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(obj, attr, val)
