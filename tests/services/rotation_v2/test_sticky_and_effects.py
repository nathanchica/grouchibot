"""Unit tests for sticky board state/protocol and post-commit effects."""

from datetime import UTC, datetime, timedelta, timezone
from typing import assert_never
from uuid import UUID, uuid4

import pytest

from data.rotation_v2.constants import RotationStatus, RotationWakeKind
from data.rotation_v2.types import CachedRotationChannelBinding
from services.rotation_v2.constants import MAX_STICKY_DISPLAY_GAPS
from services.rotation_v2.effects import (
    DeleteChannelBindingEffect,
    InvalidateServerChannelBindingsEffect,
    PutChannelBindingEffect,
    RotationPostCommitEffect,
    SchedulerWakeEffect,
    SetChannelBindingStatusEffect,
    StickyBoardEffect,
)
from services.rotation_v2.sticky import ClaimableGapDescriptor, StickyBoardStoreProtocol, StickyChannelState


def _utc(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 19, hour, minute, 0, tzinfo=UTC)


def _describe_effect(effect: RotationPostCommitEffect) -> str:
    """Exhaustively dispatches all post-commit effect union variants."""
    match effect:
        case PutChannelBindingEffect(binding=binding):
            return f"put:{binding.alias}"
        case SetChannelBindingStatusEffect(status=status):
            return f"status:{status.value}"
        case DeleteChannelBindingEffect(server_id=server_id):
            return f"delete:{server_id}"
        case InvalidateServerChannelBindingsEffect(server_id=server_id):
            return f"invalidate:{server_id}"
        case StickyBoardEffect(remove=remove):
            return f"sticky:{remove}"
        case SchedulerWakeEffect(wake_kind=wake_kind):
            return f"wake:{wake_kind.value}"
        case _ as unreachable:
            assert_never(unreachable)


def test_sticky_state_allows_more_than_display_cap_and_slices_visible_gaps():
    gaps = tuple(
        ClaimableGapDescriptor(
            slot_id=uuid4(),
            team_name="Team 1",
            slot_name=f"Slot {idx}",
            gap_start_utc=_utc(6, 0),
            gap_end_utc=_utc(6, 30),
            is_needs_cover=(idx == 0),
        )
        for idx in range(MAX_STICKY_DISPLAY_GAPS + 4)
    )
    state = StickyChannelState(
        server_id=1,
        channel_id=2,
        rotation_id=uuid4(),
        sticky_message_id=10,
        last_seen_message_id=12,
        claimable_gaps=gaps,
        has_multiple_teams=False,
    )
    assert len(state.claimable_gaps) == MAX_STICKY_DISPLAY_GAPS + 4
    assert len(state.visible_gaps) == MAX_STICKY_DISPLAY_GAPS
    assert state.visible_gaps == gaps[:MAX_STICKY_DISPLAY_GAPS]
    assert state.overflow_gap_count == 4

    empty_state = StickyChannelState(
        server_id=1,
        channel_id=2,
        rotation_id=state.rotation_id,
        sticky_message_id=10,
        last_seen_message_id=10,
        claimable_gaps=(),
    )
    assert empty_state.visible_gaps == ()
    assert empty_state.overflow_gap_count == 0

    exact_cap_state = StickyChannelState(
        server_id=1,
        channel_id=2,
        rotation_id=state.rotation_id,
        sticky_message_id=10,
        last_seen_message_id=10,
        claimable_gaps=gaps[:MAX_STICKY_DISPLAY_GAPS],
    )
    assert len(exact_cap_state.visible_gaps) == MAX_STICKY_DISPLAY_GAPS
    assert exact_cap_state.overflow_gap_count == 0


def test_sticky_store_protocol_and_post_commit_effects():
    class FakeStickyStore:
        def peek(self, *, channel_id: int) -> StickyChannelState | None:
            return None

        def put(self, state: StickyChannelState) -> bool:
            return True

        def record_message_seen(self, *, channel_id: int, message_id: int) -> StickyChannelState | None:
            return None

        def delete(
            self,
            *,
            channel_id: int | None = None,
            rotation_id: UUID | None = None,
            server_id: int | None = None,
        ) -> bool:
            return True

    store: StickyBoardStoreProtocol = FakeStickyStore()
    assert store.peek(channel_id=2) is None

    rot_id = uuid4()
    binding = CachedRotationChannelBinding(
        server_id=1,
        channel_id=2,
        rotation_id=rot_id,
        alias="main",
        status=RotationStatus.RUNNING,
    )
    put_fx = PutChannelBindingEffect(binding=binding)
    assert put_fx.server_id == 1
    assert put_fx.binding is binding

    status_fx = SetChannelBindingStatusEffect(server_id=1, rotation_id=rot_id, status=RotationStatus.STOPPED)
    assert status_fx.status is RotationStatus.STOPPED

    del_by_rot = DeleteChannelBindingEffect(server_id=1, rotation_id=rot_id)
    assert del_by_rot.rotation_id == rot_id
    assert del_by_rot.channel_id is None

    del_by_channel = DeleteChannelBindingEffect(server_id=1, channel_id=2)
    assert del_by_channel.rotation_id is None
    assert del_by_channel.channel_id == 2

    del_fx = DeleteChannelBindingEffect(server_id=1, rotation_id=rot_id, channel_id=2)
    assert del_fx.rotation_id == rot_id
    assert del_fx.channel_id == 2

    inv_fx = InvalidateServerChannelBindingsEffect(server_id=1)
    assert inv_fx.server_id == 1

    sticky_fx = StickyBoardEffect(server_id=1, channel_id=2, rotation_id=rot_id, remove=True)
    assert sticky_fx.remove is True

    wake_fx = SchedulerWakeEffect(
        wake_kind=RotationWakeKind.CHECKIN_DUE,
        wake_at_utc=_utc(6, 45),
        rotation_id=rot_id,
    )
    assert wake_fx.wake_kind is RotationWakeKind.CHECKIN_DUE

    assert [_describe_effect(fx) for fx in (put_fx, status_fx, del_fx, inv_fx, sticky_fx, wake_fx)] == [
        "put:main",
        "status:stopped",
        "delete:1",
        "invalidate:1",
        "sticky:True",
        "wake:checkin_due",
    ]

    with pytest.raises(ValueError, match="DeleteChannelBindingEffect requires rotation_id or channel_id"):
        DeleteChannelBindingEffect(server_id=1)

    naive_wake = SchedulerWakeEffect(
        wake_kind=RotationWakeKind.CHECKIN_DUE,
        wake_at_utc=datetime(2026, 12, 19, 6, 45, 0),
    )
    assert naive_wake.wake_at_utc == _utc(6, 45)
    assert naive_wake.wake_at_utc.tzinfo is UTC

    offset_wake = SchedulerWakeEffect(
        wake_kind=RotationWakeKind.CHECKIN_DUE,
        wake_at_utc=datetime(2026, 12, 19, 1, 45, 0, tzinfo=timezone(timedelta(hours=-5))),
    )
    assert offset_wake.wake_at_utc == _utc(6, 45)
    assert offset_wake.wake_at_utc.tzinfo is UTC
