"""Unit tests for rotation v2 domain state-transition events."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from data.rotation_v2.constants import (
    RotationBlockSource,
    RotationBlockVacateReason,
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationMemberRemoveReason,
    RotationPlaytimeEndReason,
    RotationStopReason,
)
from data.rotation_v2.events import (
    BlocksAssignedEvent,
    BlocksVacatedEvent,
    CheckinConfirmedEvent,
    CheckinPingedEvent,
    CheckinVacatedEvent,
    FillRequestClosedEvent,
    FillRequestOpenedEvent,
    FillRequestPingBatchSentEvent,
    FillRequestRolledOverEvent,
    PlaytimeSessionEndedEvent,
    PlaytimeSessionStartedEvent,
    RotationCreatedEvent,
    RotationDeletedEvent,
    RotationMemberRemovedEvent,
    RotationStartedEvent,
    RotationStoppedEvent,
    RotationUpdatedEvent,
    SchedulerWakeRequestedEvent,
    SlotsSwappedEvent,
    StickyBoardInvalidatedEvent,
)


def _utc(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 19, hour, minute, 0, tzinfo=UTC)


def test_lifecycle_events_normalize_utc_and_validate_reasons():
    naive = datetime(2026, 12, 19, 6, 0)
    rot_id = uuid4()

    created_ev = RotationCreatedEvent(
        rotation_id=rot_id,
        server_id=1,
        channel_id=2,
        alias="map1",
        created_by=3,
        occurred_at=naive,
    )
    assert created_ev.occurred_at == _utc(6, 0)

    started_ev = RotationStartedEvent(
        rotation_id=rot_id,
        server_id=1,
        channel_id=2,
        horizon_end_utc=datetime(2026, 12, 20, 6, 0),
        applied_seed_slot_ids=(),
        skipped_seed_slot_ids=(),
        occurred_at=naive,
    )
    assert started_ev.horizon_end_utc.tzinfo is UTC

    with pytest.raises(ValueError, match="30 boundary"):
        RotationStartedEvent(
            rotation_id=rot_id,
            server_id=1,
            channel_id=2,
            horizon_end_utc=_utc(6, 15),
            applied_seed_slot_ids=(),
            skipped_seed_slot_ids=(),
            occurred_at=naive,
        )

    stopped_ev = RotationStoppedEvent(
        rotation_id=rot_id,
        server_id=1,
        channel_id=2,
        reason=RotationStopReason.MANUAL,
        cancelled_checkin_ids=(),
        cancelled_fill_request_ids=(),
        previous_sticky_message_id=None,
        occurred_at=naive,
    )
    assert stopped_ev.reason is RotationStopReason.MANUAL

    with pytest.raises(ValueError, match="RotationStopReason"):
        RotationStoppedEvent(
            rotation_id=rot_id,
            server_id=1,
            channel_id=2,
            reason="channel_missing",  # type: ignore[arg-type]
            cancelled_checkin_ids=(),
            cancelled_fill_request_ids=(),
            previous_sticky_message_id=None,
            occurred_at=naive,
        )

    with pytest.raises(ValueError, match="non-negative"):
        RotationMemberRemovedEvent(
            rotation_id=rot_id,
            server_id=1,
            user_id=5,
            reason=RotationMemberRemoveReason.REMOVED,
            priorities_deleted=-1,
            cleared_seed_slot_ids=(),
            vacated_block_starts_utc=(),
            occurred_at=naive,
        )

    with pytest.raises(ValueError, match="RotationMemberRemoveReason"):
        RotationMemberRemovedEvent(
            rotation_id=rot_id,
            server_id=1,
            user_id=5,
            reason="removed",  # type: ignore[arg-type]
            priorities_deleted=0,
            cleared_seed_slot_ids=(),
            vacated_block_starts_utc=(),
            occurred_at=naive,
        )


def test_block_and_swap_events_validate_enums_and_distinct_slots():
    naive = datetime(2026, 12, 19, 6, 0)
    rot_id = uuid4()

    assigned_ev = BlocksAssignedEvent(
        rotation_id=rot_id,
        server_id=1,
        slot_id=uuid4(),
        user_id=5,
        source=RotationBlockSource.AUTO,
        block_starts_utc=(naive,),
        displaced_user_ids=(),
        occurred_at=naive,
    )
    assert assigned_ev.block_starts_utc[0].tzinfo is UTC

    with pytest.raises(ValueError, match="RotationBlockSource"):
        BlocksAssignedEvent(
            rotation_id=rot_id,
            server_id=1,
            slot_id=uuid4(),
            user_id=5,
            source="auto",  # type: ignore[arg-type]
            block_starts_utc=(_utc(7, 0),),
            displaced_user_ids=(),
            occurred_at=naive,
        )

    vacated_ev = BlocksVacatedEvent(
        rotation_id=rot_id,
        server_id=1,
        slot_id=uuid4(),
        previous_user_id=5,
        block_starts_utc=(_utc(7, 0),),
        reason=RotationBlockVacateReason.SHIFT_DROPPED,
        occurred_at=naive,
    )
    assert vacated_ev.reason is RotationBlockVacateReason.SHIFT_DROPPED

    same_slot = uuid4()
    with pytest.raises(ValueError, match="distinct"):
        SlotsSwappedEvent(
            rotation_id=rot_id,
            server_id=1,
            slot_a_id=same_slot,
            slot_b_id=same_slot,
            moved_from_a_user_id=1,
            moved_from_b_user_id=2,
            displaced_user_ids=(),
            occurred_at=naive,
        )
    with pytest.raises(ValueError, match="At least one"):
        SlotsSwappedEvent(
            rotation_id=rot_id,
            server_id=1,
            slot_a_id=uuid4(),
            slot_b_id=uuid4(),
            moved_from_a_user_id=None,
            moved_from_b_user_id=None,
            displaced_user_ids=(),
            occurred_at=naive,
        )


def test_checkin_events_enforce_terminal_statuses_and_18h_cap():
    naive = datetime(2026, 12, 19, 6, 0)
    rot_id = uuid4()

    with pytest.raises(ValueError, match="declined"):
        CheckinVacatedEvent(
            rotation_id=rot_id,
            server_id=1,
            checkin_id=uuid4(),
            slot_id=uuid4(),
            user_id=5,
            status=RotationCheckinStatus.CONFIRMED,
            vacated_block_starts_utc=(_utc(7, 0),),
            occurred_at=naive,
        )
    with pytest.raises(ValueError, match="declined"):
        CheckinVacatedEvent(
            rotation_id=rot_id,
            server_id=1,
            checkin_id=uuid4(),
            slot_id=uuid4(),
            user_id=5,
            status="declined",  # type: ignore[arg-type]
            vacated_block_starts_utc=(_utc(7, 0),),
            occurred_at=naive,
        )

    exact_18h_pinged = CheckinPingedEvent(
        rotation_id=rot_id,
        server_id=1,
        checkin_id=uuid4(),
        slot_id=uuid4(),
        user_id=5,
        shift_start_utc=_utc(6, 0),
        shift_end_utc=datetime(2026, 12, 20, 0, 0, tzinfo=UTC),
        deadline_at=naive,
        occurred_at=datetime(2026, 12, 19, 5, 45),
    )
    assert exact_18h_pinged.shift_end_utc == datetime(2026, 12, 20, 0, 0, tzinfo=UTC)
    assert exact_18h_pinged.deadline_at == exact_18h_pinged.shift_start_utc
    assert exact_18h_pinged.occurred_at.tzinfo is UTC

    exact_18h_confirmed = CheckinConfirmedEvent(
        rotation_id=rot_id,
        server_id=1,
        checkin_id=uuid4(),
        slot_id=uuid4(),
        user_id=5,
        shift_start_utc=_utc(0, 0),
        shift_end_utc=_utc(18, 0),
        occurred_at=naive,
    )
    assert exact_18h_confirmed.shift_end_utc == _utc(18, 0)

    with pytest.raises(ValueError, match="18 hours"):
        CheckinPingedEvent(
            rotation_id=rot_id,
            server_id=1,
            checkin_id=uuid4(),
            slot_id=uuid4(),
            user_id=5,
            shift_start_utc=_utc(6, 0),
            shift_end_utc=datetime(2026, 12, 20, 0, 30, tzinfo=UTC),
            deadline_at=naive,
            occurred_at=datetime(2026, 12, 19, 5, 45),
        )
    with pytest.raises(ValueError, match="18 hours"):
        CheckinConfirmedEvent(
            rotation_id=rot_id,
            server_id=1,
            checkin_id=uuid4(),
            slot_id=uuid4(),
            user_id=5,
            shift_start_utc=_utc(0, 0),
            shift_end_utc=_utc(18, 30),
            occurred_at=naive,
        )


def test_fill_request_events_validate_cover_holder_rollover_and_closure():
    naive = datetime(2026, 12, 19, 6, 0)
    rot_id = uuid4()

    fill_ev = FillRequestOpenedEvent(
        rotation_id=rot_id,
        server_id=1,
        fill_request_id=uuid4(),
        slot_id=uuid4(),
        holder_user_id=5,
        reason=RotationFillReason.COVER_REQUESTED,
        gap_start_utc=naive,
        gap_end_utc=datetime(2026, 12, 19, 7, 0),
        occurred_at=naive,
    )
    assert fill_ev.gap_end_utc.tzinfo is UTC

    # Pre-start imminent cover event uses reason=COVER_REQUESTED with holder_user_id=None.
    pre_start_cover_ev = FillRequestOpenedEvent(
        rotation_id=rot_id,
        server_id=1,
        fill_request_id=uuid4(),
        slot_id=uuid4(),
        holder_user_id=None,
        reason=RotationFillReason.COVER_REQUESTED,
        gap_start_utc=naive,
        gap_end_utc=datetime(2026, 12, 19, 7, 0),
        occurred_at=naive,
    )
    assert pre_start_cover_ev.holder_user_id is None

    with pytest.raises(ValueError, match="terminal"):
        FillRequestClosedEvent(
            rotation_id=rot_id,
            server_id=1,
            fill_request_id=uuid4(),
            slot_id=uuid4(),
            status=RotationFillStatus.ACTIVE,
            claimed_by_user_id=None,
            prompt_message_id=None,
            occurred_at=naive,
        )
    with pytest.raises(ValueError, match="filled"):
        FillRequestClosedEvent(
            rotation_id=rot_id,
            server_id=1,
            fill_request_id=uuid4(),
            slot_id=uuid4(),
            status=RotationFillStatus.CANCELLED,
            claimed_by_user_id=5,
            prompt_message_id=None,
            occurred_at=naive,
        )

    with pytest.raises(ValueError, match="must be after previous_target_block_utc"):
        FillRequestRolledOverEvent(
            rotation_id=rot_id,
            server_id=1,
            fill_request_id=uuid4(),
            slot_id=uuid4(),
            previous_target_block_utc=_utc(7, 0),
            new_target_block_utc=_utc(7, 0),
            occurred_at=naive,
        )


def test_playtime_sticky_and_wake_events():
    naive = datetime(2026, 12, 19, 6, 0)
    rot_id = uuid4()

    sticky_ev = StickyBoardInvalidatedEvent(
        rotation_id=rot_id,
        server_id=1,
        channel_id=2,
        remove=True,
        occurred_at=naive,
    )
    assert sticky_ev.remove is True

    with pytest.raises(ValueError, match="non-negative"):
        PlaytimeSessionEndedEvent(
            rotation_id=rot_id,
            server_id=1,
            session_id=uuid4(),
            slot_id=uuid4(),
            user_id=5,
            elapsed_seconds=-10,
            end_reason=RotationPlaytimeEndReason.DROPPED,
            ended_at=naive,
            occurred_at=naive,
        )

    with pytest.raises(ValueError, match="RotationPlaytimeEndReason"):
        PlaytimeSessionEndedEvent(
            rotation_id=rot_id,
            server_id=1,
            session_id=uuid4(),
            slot_id=uuid4(),
            user_id=5,
            elapsed_seconds=10,
            end_reason="dropped",  # type: ignore[arg-type]
            ended_at=naive,
            occurred_at=naive,
        )

    with pytest.raises(ValueError, match="RotationWakeKind"):
        SchedulerWakeRequestedEvent(
            rotation_id=rot_id,
            server_id=1,
            wake_kind="checkin_due",  # type: ignore[arg-type]
            wake_at_utc=naive,
            occurred_at=naive,
        )


def test_event_parity_and_nonempty_tuple_invariants():
    naive = datetime(2026, 12, 19, 6, 0)
    rot_id = uuid4()
    slot_id = uuid4()

    # Whitespace-only aliases are rejected.
    with pytest.raises(ValueError, match="visible characters"):
        RotationCreatedEvent(
            rotation_id=rot_id,
            server_id=1,
            channel_id=2,
            alias="   ",
            created_by=3,
            occurred_at=naive,
        )

    # Seed slot IDs on start must be UUID tuples and disjoint.
    with pytest.raises(ValueError, match="disjoint"):
        RotationStartedEvent(
            rotation_id=rot_id,
            server_id=1,
            channel_id=2,
            horizon_end_utc=datetime(2026, 12, 20, 6, 0),
            applied_seed_slot_ids=(slot_id,),
            skipped_seed_slot_ids=(slot_id,),
            occurred_at=naive,
        )
    with pytest.raises(ValueError, match="tuple of UUIDs"):
        RotationStoppedEvent(
            rotation_id=rot_id,
            server_id=1,
            channel_id=2,
            reason=RotationStopReason.MANUAL,
            cancelled_checkin_ids=[uuid4()],  # type: ignore[arg-type]
            cancelled_fill_request_ids=(),
            previous_sticky_message_id=None,
            occurred_at=naive,
        )
    with pytest.raises(ValueError, match="cleared_seed_slot_ids must be a UUID"):
        RotationMemberRemovedEvent(
            rotation_id=rot_id,
            server_id=1,
            user_id=5,
            reason=RotationMemberRemoveReason.REMOVED,
            priorities_deleted=0,
            cleared_seed_slot_ids=("not-a-uuid",),  # type: ignore[arg-type]
            vacated_block_starts_utc=(),
            occurred_at=naive,
        )

    # Empty block tuples and empty ping batches are rejected.
    with pytest.raises(ValueError, match="at least one block start"):
        BlocksAssignedEvent(
            rotation_id=rot_id,
            server_id=1,
            slot_id=slot_id,
            user_id=5,
            source=RotationBlockSource.AUTO,
            block_starts_utc=(),
            displaced_user_ids=(),
            occurred_at=naive,
        )
    with pytest.raises(ValueError, match="at least one block start"):
        BlocksVacatedEvent(
            rotation_id=rot_id,
            server_id=1,
            slot_id=slot_id,
            previous_user_id=5,
            block_starts_utc=(),
            reason=RotationBlockVacateReason.SLOT_UNASSIGNED,
            occurred_at=naive,
        )
    with pytest.raises(ValueError, match="at least one user ID"):
        FillRequestPingBatchSentEvent(
            rotation_id=rot_id,
            server_id=1,
            fill_request_id=uuid4(),
            slot_id=slot_id,
            pinged_user_ids=(),
            next_ping_at=None,
            occurred_at=naive,
        )

    # Swapping cannot move the same user from both slots.
    with pytest.raises(ValueError, match="must be distinct"):
        SlotsSwappedEvent(
            rotation_id=rot_id,
            server_id=1,
            slot_a_id=uuid4(),
            slot_b_id=uuid4(),
            moved_from_a_user_id=7,
            moved_from_b_user_id=7,
            displaced_user_ids=(),
            occurred_at=naive,
        )

    # StickyBoardInvalidatedEvent enforces boolean remove flag.
    with pytest.raises(ValueError, match="remove must be a boolean"):
        StickyBoardInvalidatedEvent(
            rotation_id=rot_id,
            server_id=1,
            channel_id=2,
            remove=1,  # type: ignore[arg-type]
            occurred_at=naive,
        )

    # RotationStartedEvent enforces horizon_end_utc > occurred_at.
    with pytest.raises(ValueError, match="horizon_end_utc must be after occurred_at"):
        RotationStartedEvent(
            rotation_id=rot_id,
            server_id=1,
            channel_id=2,
            horizon_end_utc=_utc(6, 0),
            applied_seed_slot_ids=(),
            skipped_seed_slot_ids=(),
            occurred_at=_utc(6, 0),
        )

    # CheckinPingedEvent enforces occurred_at <= deadline_at <= shift_start_utc.
    with pytest.raises(ValueError, match="deadline_at cannot be earlier than occurred_at"):
        CheckinPingedEvent(
            rotation_id=rot_id,
            server_id=1,
            checkin_id=uuid4(),
            slot_id=slot_id,
            user_id=5,
            shift_start_utc=_utc(7, 0),
            shift_end_utc=_utc(8, 0),
            deadline_at=_utc(6, 44),
            occurred_at=_utc(6, 45),
        )
    with pytest.raises(ValueError, match="deadline_at cannot be after shift_start_utc"):
        CheckinPingedEvent(
            rotation_id=rot_id,
            server_id=1,
            checkin_id=uuid4(),
            slot_id=slot_id,
            user_id=5,
            shift_start_utc=_utc(7, 0),
            shift_end_utc=_utc(8, 0),
            deadline_at=_utc(7, 1),
            occurred_at=_utc(6, 45),
        )

    # RotationUpdatedEvent, RotationDeletedEvent, and PlaytimeSessionStartedEvent.
    updated_ev = RotationUpdatedEvent(
        rotation_id=rot_id,
        server_id=1,
        channel_id=2,
        previous_channel_id=3,
        alias="map2",
        previous_alias="map1",
        occurred_at=naive,
    )
    assert updated_ev.previous_alias == "map1"
    with pytest.raises(ValueError, match="visible characters"):
        RotationUpdatedEvent(
            rotation_id=rot_id,
            server_id=1,
            channel_id=2,
            previous_channel_id=None,
            alias="map2",
            previous_alias="   ",
            occurred_at=naive,
        )

    deleted_ev = RotationDeletedEvent(
        rotation_id=rot_id,
        server_id=1,
        channel_id=2,
        alias="map2",
        role_id=4,
        previous_sticky_message_id=5,
        occurred_at=naive,
    )
    assert deleted_ev.role_id == 4
    with pytest.raises(ValueError, match="visible characters"):
        RotationDeletedEvent(
            rotation_id=rot_id,
            server_id=1,
            channel_id=2,
            alias=" ",
            role_id=None,
            previous_sticky_message_id=None,
            occurred_at=naive,
        )

    started_session_ev = PlaytimeSessionStartedEvent(
        rotation_id=rot_id,
        server_id=1,
        session_id=uuid4(),
        slot_id=slot_id,
        user_id=5,
        started_at=naive,
        occurred_at=naive,
    )
    assert started_session_ev.started_at.tzinfo is UTC
