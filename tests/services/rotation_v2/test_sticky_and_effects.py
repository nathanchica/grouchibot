"""Unit tests for sticky board state/protocol and post-commit effects."""

from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import pytest

from data.rotation_v2.constants import RotationStatus, RotationWakeKind
from data.rotation_v2.types import CachedRotationChannelBinding
from services.rotation_v2.constants import MAX_STICKY_DISPLAY_GAPS
from services.rotation_v2.effects import (
    ChannelBindingEffect,
    ChannelBindingEffectKind,
    SchedulerWakeEffect,
    StickyBoardEffect,
)
from services.rotation_v2.sticky import ClaimableGapDescriptor, StickyBoardStoreProtocol, StickyChannelState


def _utc(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 19, hour, minute, 0, tzinfo=UTC)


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
        def peek(self, *, channel_id):
            return None

        def put(self, state):
            return True

        def record_message_seen(self, *, channel_id, message_id):
            return None

        def delete(self, *, channel_id=None, rotation_id=None, server_id=None):
            return True

    assert isinstance(FakeStickyStore(), StickyBoardStoreProtocol)

    rot_id = uuid4()
    binding = CachedRotationChannelBinding(
        server_id=1,
        channel_id=2,
        rotation_id=rot_id,
        alias="main",
        status=RotationStatus.RUNNING,
    )
    put_fx = ChannelBindingEffect.put(binding=binding)
    assert put_fx.kind is ChannelBindingEffectKind.PUT
    assert put_fx.server_id == 1
    assert put_fx.binding is binding

    status_fx = ChannelBindingEffect.set_status(server_id=1, rotation_id=rot_id, status=RotationStatus.STOPPED)
    assert status_fx.kind is ChannelBindingEffectKind.SET_STATUS
    assert status_fx.status is RotationStatus.STOPPED

    del_fx = ChannelBindingEffect.delete(server_id=1, rotation_id=rot_id, channel_id=2)
    assert del_fx.kind is ChannelBindingEffectKind.DELETE
    assert del_fx.channel_id == 2

    inv_fx = ChannelBindingEffect.invalidate_server(server_id=1)
    assert inv_fx.kind is ChannelBindingEffectKind.INVALIDATE_SERVER

    sticky_fx = StickyBoardEffect(server_id=1, channel_id=2, rotation_id=rot_id, remove=True)
    assert sticky_fx.remove is True
    for bad_remove in ("false", 1):
        with pytest.raises(ValueError, match="remove must be a boolean"):
            StickyBoardEffect(server_id=1, channel_id=2, rotation_id=rot_id, remove=bad_remove)  # type: ignore[arg-type]

    wake_fx = SchedulerWakeEffect(
        wake_kind=RotationWakeKind.CHECKIN_DUE,
        wake_at_utc=_utc(6, 45),
        rotation_id=rot_id,
    )
    assert wake_fx.wake_kind is RotationWakeKind.CHECKIN_DUE

    with pytest.raises(ValueError, match="ChannelBindingEffectKind"):
        ChannelBindingEffect(kind="put", server_id=1, binding=binding)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="PUT effect requires binding"):
        ChannelBindingEffect(kind=ChannelBindingEffectKind.PUT, server_id=1)
    with pytest.raises(ValueError, match="server_id must match"):
        ChannelBindingEffect(kind=ChannelBindingEffectKind.PUT, server_id=99, binding=binding)
    with pytest.raises(ValueError, match="PUT effect cannot set"):
        ChannelBindingEffect(kind=ChannelBindingEffectKind.PUT, server_id=1, binding=binding, channel_id=2)

    with pytest.raises(ValueError, match="SET_STATUS effect requires rotation_id"):
        ChannelBindingEffect(kind=ChannelBindingEffectKind.SET_STATUS, server_id=1, status=RotationStatus.RUNNING)
    with pytest.raises(ValueError, match="RotationStatus"):
        ChannelBindingEffect(
            kind=ChannelBindingEffectKind.SET_STATUS,
            server_id=1,
            rotation_id=rot_id,
            status="running",  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="SET_STATUS effect cannot set"):
        ChannelBindingEffect(
            kind=ChannelBindingEffectKind.SET_STATUS,
            server_id=1,
            rotation_id=rot_id,
            status=RotationStatus.RUNNING,
            channel_id=2,
        )

    with pytest.raises(ValueError, match="DELETE effect requires rotation_id or channel_id"):
        ChannelBindingEffect.delete(server_id=1)
    with pytest.raises(ValueError, match="DELETE effect cannot set"):
        ChannelBindingEffect(kind=ChannelBindingEffectKind.DELETE, server_id=1, rotation_id=rot_id, binding=binding)

    with pytest.raises(ValueError, match="INVALIDATE_SERVER effect cannot set"):
        ChannelBindingEffect(kind=ChannelBindingEffectKind.INVALIDATE_SERVER, server_id=1, rotation_id=rot_id)

    with pytest.raises(ValueError, match="RotationWakeKind"):
        SchedulerWakeEffect(wake_kind="checkin_due", wake_at_utc=_utc(6, 45))  # type: ignore[arg-type]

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

    with pytest.raises(TypeError, match="Expected datetime"):
        SchedulerWakeEffect(
            wake_kind=RotationWakeKind.CHECKIN_DUE,
            wake_at_utc="2026-12-19T06:45:00Z",  # type: ignore[arg-type]
        )
