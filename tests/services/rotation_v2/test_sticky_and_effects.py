"""Unit tests for sticky board state/store and post-commit effect dispatching."""

import ast
import asyncio
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import assert_never
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from data import client
from data.client import DbLifecycleState
from data.rotation_v2.cache import RotationChannelCache
from data.rotation_v2.constants import RotationStatus, RotationWakeKind
from data.rotation_v2.types import CachedRotationChannelBinding
from data.rotation_v2.uow import SqlAlchemyRotationUnitOfWork
from services.rotation_v2.constants import MAX_STICKY_DISPLAY_GAPS
from services.rotation_v2.effects import (
    DeleteChannelBindingEffect,
    InvalidateServerChannelBindingsEffect,
    PutChannelBindingEffect,
    RotationEffectDispatcher,
    RotationPostCommitEffect,
    SchedulerWakeEffect,
    SetChannelBindingStatusEffect,
    StickyBoardEffect,
    apply_channel_binding_effect,
    merge_post_commit_effects,
    sort_wake_effects,
)
from services.rotation_v2.sticky import (
    ClaimableGapDescriptor,
    StickyBoardStore,
    StickyBoardStoreProtocol,
    StickyChannelState,
    clear_sticky_board_store,
    get_sticky_board_store,
)
from tests.data.rotation_v2.repo_helpers import make_mock_session

FORBIDDEN_SERVICE_IMPORT_ROOTS: frozenset[str] = frozenset(
    {"bot", "cogs", "command_docs", "core", "discord", "handlers", "views"}
)


def _utc(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 19, hour, minute, 0, tzinfo=UTC)


def _sticky(
    *,
    server_id: int = 100,
    channel_id: int = 200,
    rotation_id: UUID | None = None,
    sticky_message_id: int = 10,
    last_seen_message_id: int = 10,
) -> StickyChannelState:
    return StickyChannelState(
        server_id=server_id,
        channel_id=channel_id,
        rotation_id=rotation_id or uuid4(),
        sticky_message_id=sticky_message_id,
        last_seen_message_id=last_seen_message_id,
    )


def _binding(
    *,
    server_id: int = 100,
    channel_id: int = 200,
    rotation_id: UUID | None = None,
    alias: str = "main",
    status: RotationStatus = RotationStatus.RUNNING,
) -> CachedRotationChannelBinding:
    return CachedRotationChannelBinding(
        server_id=server_id,
        channel_id=channel_id,
        rotation_id=rotation_id or uuid4(),
        alias=alias,
        status=status,
    )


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
    assert state.is_buried is True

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
    assert empty_state.is_buried is False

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


def test_sticky_dataclass_validation_and_utc_normalization():
    offset_tz = timezone(timedelta(hours=-5))
    gap = ClaimableGapDescriptor(
        slot_id=uuid4(),
        team_name="Team 1",
        slot_name="Top",
        gap_start_utc=datetime(2026, 12, 19, 1, 0, 0, tzinfo=offset_tz),
        gap_end_utc=datetime(2026, 12, 19, 1, 30, 0, tzinfo=offset_tz),
    )
    assert gap.gap_start_utc == _utc(6, 0)
    assert gap.gap_end_utc == _utc(6, 30)

    with pytest.raises(ValueError, match="team_name"):
        ClaimableGapDescriptor(
            slot_id=uuid4(),
            team_name="   ",
            slot_name="Top",
            gap_start_utc=_utc(6, 0),
            gap_end_utc=_utc(6, 30),
        )
    with pytest.raises(ValueError, match="slot_name"):
        ClaimableGapDescriptor(
            slot_id=uuid4(),
            team_name="Team 1",
            slot_name="",
            gap_start_utc=_utc(6, 0),
            gap_end_utc=_utc(6, 30),
        )
    with pytest.raises(ValueError, match="gap_end_utc must be after"):
        ClaimableGapDescriptor(
            slot_id=uuid4(),
            team_name="Team 1",
            slot_name="Top",
            gap_start_utc=_utc(6, 0),
            gap_end_utc=_utc(6, 0),
        )

    with pytest.raises(ValueError, match="server_id"):
        _sticky(server_id=0)
    with pytest.raises(ValueError, match="channel_id"):
        _sticky(channel_id=-1)
    with pytest.raises(ValueError, match="sticky_message_id"):
        _sticky(sticky_message_id=0)
    with pytest.raises(ValueError, match="last_seen_message_id"):
        _sticky(sticky_message_id=10, last_seen_message_id=9)


def test_sticky_board_store_operations_and_scope_isolation():
    current_lifecycle_state: list[DbLifecycleState] = [(True, 1)]
    store = StickyBoardStore(lifecycle_state_provider=lambda: current_lifecycle_state[0])
    proto_store: StickyBoardStoreProtocol = store
    assert proto_store is store

    rot_a = uuid4()
    rot_b = uuid4()
    state_a = _sticky(server_id=100, channel_id=200, rotation_id=rot_a, sticky_message_id=10, last_seen_message_id=10)
    state_b = _sticky(server_id=200, channel_id=300, rotation_id=rot_b, sticky_message_id=20, last_seen_message_id=20)

    assert store.peek(channel_id=200) is None
    assert store.peek_by_rotation(rotation_id=rot_a) is None
    assert store.peek_all() == ()
    assert store.record_message_seen(channel_id=200, message_id=15) is None

    assert store.put(state_a) is True
    assert store.put(state_b) is True
    assert store.peek(channel_id=200) == state_a
    assert store.peek_by_rotation(rotation_id=rot_a) == state_a
    assert store.peek_all() == (state_a, state_b)
    assert store.peek_all(server_id=200) == (state_b,)

    # Move rot_a to channel 201: old channel entry is evicted and index points to 201.
    moved_a = _sticky(server_id=100, channel_id=201, rotation_id=rot_a, sticky_message_id=11, last_seen_message_id=11)
    assert store.put(moved_a) is True
    assert store.peek(channel_id=200) is None
    assert store.peek(channel_id=201) == moved_a
    assert store.peek_by_rotation(rotation_id=rot_a) == moved_a

    # Takeover: rot_b moves onto channel 201, evicting rot_a and cleaning secondary index.
    takeover_b = _sticky(
        server_id=100,
        channel_id=201,
        rotation_id=rot_b,
        sticky_message_id=30,
        last_seen_message_id=30,
    )
    assert store.put(takeover_b) is True
    assert store.peek_by_rotation(rotation_id=rot_a) is None
    assert store.peek_by_rotation(rotation_id=rot_b) == takeover_b
    assert store.peek(channel_id=300) is None

    # Message tracking validates message_id, ignores own/older IDs, and advances on newer ones.
    with pytest.raises(ValueError, match="message_id"):
        store.record_message_seen(channel_id=201, message_id=0)
    assert store.record_message_seen(channel_id=201, message_id=30) == takeover_b
    assert store.record_message_seen(channel_id=201, message_id=25) == takeover_b
    advanced = store.record_message_seen(channel_id=201, message_id=45)
    assert advanced is not None
    assert advanced.last_seen_message_id == 45
    assert advanced.is_buried is True

    # Delete validation and fast/multi-filter paths.
    with pytest.raises(ValueError, match="At least one"):
        store.delete()
    assert store.delete(channel_id=999) is False
    assert store.delete(rotation_id=rot_b) is True
    assert store.peek(channel_id=201) is None

    assert store.put(state_a) is True
    assert store.put(state_b) is True
    assert store.delete(channel_id=200) is True
    assert store.peek_by_rotation(rotation_id=rot_a) is None
    assert store.delete(server_id=200) is True
    assert store.peek_all() == ()

    # Lifecycle state isolation: stale state rejected, lifecycle state change hides and clears prior entries.
    assert store.put(state_a, lifecycle_state=(True, 1)) is True
    assert store.put(state_b, lifecycle_state=(True, 999)) is False
    current_lifecycle_state[0] = (True, 2)
    assert store.peek(channel_id=200) is None
    assert store.peek_by_rotation(rotation_id=rot_a) is None
    assert store.peek_all() == ()
    assert store.record_message_seen(channel_id=200, message_id=50) is None
    assert store.clear(lifecycle_state=(True, 1)) is False
    assert store.put(state_b) is True
    assert store.clear() is True
    assert store.peek_all() == ()

    # Default singleton accessors.
    default_store = get_sticky_board_store()
    assert default_store is get_sticky_board_store()
    assert default_store.put(state_a) is True
    assert clear_sticky_board_store() is True
    assert default_store.peek(channel_id=200) is None


def test_sticky_store_protocol_and_post_commit_effects():
    class FakeStickyStore:
        def peek(self, *, channel_id: int) -> StickyChannelState | None:
            return None

        def peek_by_rotation(self, *, rotation_id: UUID) -> StickyChannelState | None:
            return None

        def peek_all(self, *, server_id: int | None = None) -> tuple[StickyChannelState, ...]:
            return ()

        def put(self, state: StickyChannelState, *, lifecycle_state: DbLifecycleState | None = None) -> bool:
            return True

        def record_message_seen(
            self,
            *,
            channel_id: int,
            message_id: int,
            lifecycle_state: DbLifecycleState | None = None,
        ) -> StickyChannelState | None:
            return None

        def delete(
            self,
            *,
            channel_id: int | None = None,
            rotation_id: UUID | None = None,
            server_id: int | None = None,
            lifecycle_state: DbLifecycleState | None = None,
        ) -> bool:
            return True

        def clear(self, *, lifecycle_state: DbLifecycleState | None = None) -> bool:
            return True

    store: StickyBoardStoreProtocol = FakeStickyStore()
    assert store.peek(channel_id=2) is None

    rot_id = uuid4()
    binding = _binding(server_id=1, channel_id=2, rotation_id=rot_id, alias="main", status=RotationStatus.RUNNING)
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

    sticky_fx = StickyBoardEffect(server_id=1, channel_id=2, rotation_id=rot_id, remove=True, sticky_message_id=50)
    assert sticky_fx.remove is True
    assert sticky_fx.sticky_message_id == 50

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
    with pytest.raises(ValueError, match="server_id"):
        SetChannelBindingStatusEffect(server_id=0, rotation_id=rot_id, status=RotationStatus.STOPPED)
    with pytest.raises(ValueError, match="server_id"):
        InvalidateServerChannelBindingsEffect(server_id=0)
    with pytest.raises(ValueError, match="sticky_message_id"):
        StickyBoardEffect(server_id=1, channel_id=2, rotation_id=rot_id, sticky_message_id=0)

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


def test_apply_channel_binding_effect_reconciles_sticky_store():
    cache = RotationChannelCache()
    sticky_store = StickyBoardStore()
    rot_a = uuid4()
    rot_b = uuid4()
    b_a = _binding(server_id=100, channel_id=200, rotation_id=rot_a, alias="alpha", status=RotationStatus.RUNNING)
    s_a = _sticky(server_id=100, channel_id=200, rotation_id=rot_a, sticky_message_id=10, last_seen_message_id=10)

    assert cache.put_server_bindings(server_id=100, bindings=(b_a,)) is True
    assert sticky_store.put(s_a) is True

    # Renaming the same running rotation on the same channel preserves its sticky state.
    renamed = _binding(server_id=100, channel_id=200, rotation_id=rot_a, alias="alpha2", status=RotationStatus.RUNNING)
    assert (
        apply_channel_binding_effect(
            effect=PutChannelBindingEffect(binding=renamed),
            channel_cache=cache,
            sticky_store=sticky_store,
        )
        is True
    )
    assert cache.peek_binding(server_id=100, channel_id=200) == renamed
    assert sticky_store.peek(channel_id=200) == s_a

    # Moving rot_a to channel 201 clears the old channel's sticky state.
    moved = _binding(server_id=100, channel_id=201, rotation_id=rot_a, alias="alpha2", status=RotationStatus.RUNNING)
    assert (
        apply_channel_binding_effect(
            effect=PutChannelBindingEffect(binding=moved),
            channel_cache=cache,
            sticky_store=sticky_store,
        )
        is True
    )
    assert sticky_store.peek(channel_id=200) is None
    assert cache.peek_binding(server_id=100, channel_id=201) == moved

    # Rebinding channel 201 to a different running rotation clears the previous rotation's sticky state.
    sticky_moved = _sticky(
        server_id=100, channel_id=201, rotation_id=rot_a, sticky_message_id=20, last_seen_message_id=20
    )
    assert sticky_store.put(sticky_moved) is True
    b_b = _binding(server_id=100, channel_id=201, rotation_id=rot_b, alias="beta", status=RotationStatus.RUNNING)
    assert (
        apply_channel_binding_effect(
            effect=PutChannelBindingEffect(binding=b_b),
            channel_cache=cache,
            sticky_store=sticky_store,
        )
        is True
    )
    assert sticky_store.peek(channel_id=201) is None

    # Stopping clears sticky state and updates cached status.
    sticky_b = _sticky(server_id=100, channel_id=201, rotation_id=rot_b, sticky_message_id=30, last_seen_message_id=30)
    assert sticky_store.put(sticky_b) is True
    assert (
        apply_channel_binding_effect(
            effect=SetChannelBindingStatusEffect(server_id=100, rotation_id=rot_b, status=RotationStatus.STOPPED),
            channel_cache=cache,
            sticky_store=sticky_store,
        )
        is True
    )
    assert sticky_store.peek(channel_id=201) is None
    updated_b = cache.peek_binding(server_id=100, channel_id=201)
    assert updated_b is not None and updated_b.is_running is False

    # Deleting and invalidating clear sticky state and update/dirty cache.
    assert sticky_store.put(sticky_b) is True
    assert (
        apply_channel_binding_effect(
            effect=DeleteChannelBindingEffect(server_id=100, rotation_id=rot_b),
            channel_cache=cache,
            sticky_store=sticky_store,
        )
        is True
    )
    assert sticky_store.peek(channel_id=201) is None
    assert cache.peek_binding(server_id=100, channel_id=201) is None

    # Two-selector delete under drift removes rot_a's sticky entry without touching rot_b on channel 201.
    sticky_a_old = _sticky(
        server_id=100,
        channel_id=200,
        rotation_id=rot_a,
        sticky_message_id=40,
        last_seen_message_id=40,
    )
    assert sticky_store.put(sticky_a_old) is True
    assert sticky_store.put(sticky_b) is True
    assert cache.put_server_bindings(server_id=100, bindings=(b_b,)) is True
    assert (
        apply_channel_binding_effect(
            effect=DeleteChannelBindingEffect(server_id=100, rotation_id=rot_a, channel_id=201),
            channel_cache=cache,
            sticky_store=sticky_store,
        )
        is False
    )
    assert sticky_store.peek_by_rotation(rotation_id=rot_a) is None
    assert sticky_store.peek(channel_id=201) == sticky_b
    assert cache.lookup_binding(server_id=100, channel_id=201) == (False, None)

    # Channel-only delete clears channel 201's sticky state when rotation_id is absent.
    assert cache.put_server_bindings(server_id=100, bindings=(b_b,)) is True
    assert (
        apply_channel_binding_effect(
            effect=DeleteChannelBindingEffect(server_id=100, channel_id=201),
            channel_cache=cache,
            sticky_store=sticky_store,
        )
        is True
    )
    assert sticky_store.peek(channel_id=201) is None
    assert cache.peek_binding(server_id=100, channel_id=201) is None

    assert sticky_store.put(sticky_b) is True
    assert (
        apply_channel_binding_effect(
            effect=InvalidateServerChannelBindingsEffect(server_id=100),
            channel_cache=cache,
            sticky_store=sticky_store,
        )
        is True
    )
    assert sticky_store.peek(channel_id=201) is None
    assert cache.lookup_binding(server_id=100, channel_id=201) == (False, None)


async def test_effect_dispatcher_isolation_and_cancellation():
    cache = RotationChannelCache()
    sticky_store = StickyBoardStore()
    rot_id = uuid4()
    binding = _binding(server_id=100, channel_id=200, rotation_id=rot_id)
    assert cache.put_server_bindings(server_id=100, bindings=()) is True

    wakes: list[SchedulerWakeEffect] = []

    async def _failing_sticky(_effect: StickyBoardEffect) -> None:
        raise RuntimeError("discord unavailable")

    dispatcher = RotationEffectDispatcher(
        channel_cache=cache,
        sticky_store=sticky_store,
        sticky_handler=_failing_sticky,
        wake_handler=lambda effect: wakes.append(effect),
    )
    wake_fx = SchedulerWakeEffect(wake_kind=RotationWakeKind.CHECKIN_DUE, wake_at_utc=_utc(7, 0), rotation_id=rot_id)
    result = await dispatcher.dispatch(
        (
            PutChannelBindingEffect(binding=binding),
            StickyBoardEffect(server_id=100, channel_id=200, rotation_id=rot_id),
            wake_fx,
        )
    )
    assert result.ok is False
    assert result.dispatched_channel_effects == 1
    assert result.dispatched_sticky_effects == 0
    assert result.dispatched_wake_effects == 1
    assert len(result.failures) == 1
    assert wakes == [wake_fx]

    # Missing handlers count as skipped.
    noop_dispatcher = RotationEffectDispatcher(channel_cache=cache)
    skipped_res = await noop_dispatcher.dispatch(
        (
            StickyBoardEffect(server_id=100, channel_id=200, rotation_id=rot_id),
            wake_fx,
        )
    )
    assert skipped_res.ok is True
    assert skipped_res.skipped_effects == 2

    # CancelledError must propagate instead of being swallowed as EffectDispatchFailure.
    async def _cancelled_sticky(_effect: StickyBoardEffect) -> None:
        raise asyncio.CancelledError()

    cancel_dispatcher = RotationEffectDispatcher(channel_cache=cache, sticky_handler=_cancelled_sticky)
    with pytest.raises(asyncio.CancelledError):
        await cancel_dispatcher.dispatch((StickyBoardEffect(server_id=100, channel_id=200, rotation_id=rot_id),))


async def test_effect_dispatcher_run_channel_mutation_lock_boundary_and_recovery():
    def _uow_factory():
        return SqlAlchemyRotationUnitOfWork(session_factory=make_mock_session)

    cache = RotationChannelCache(uow_factory=_uow_factory)
    sticky_store = StickyBoardStore()
    rot_id = uuid4()
    binding = _binding(server_id=100, channel_id=200, rotation_id=rot_id, status=RotationStatus.RUNNING)
    other_binding = _binding(server_id=200, channel_id=300, rotation_id=uuid4(), status=RotationStatus.RUNNING)
    assert cache.put_server_bindings(server_id=100, bindings=()) is True
    assert cache.put_server_bindings(server_id=200, bindings=(other_binding,)) is True

    lock_held_during_sticky: list[bool] = []
    lock_held_during_wake: list[bool] = []

    async def _sticky_handler(_effect: StickyBoardEffect) -> None:
        lock_held_during_sticky.append(cache._cache._locks.is_locked(100))

    async def _wake_handler(_effect: SchedulerWakeEffect) -> None:
        lock_held_during_wake.append(cache._cache._locks.is_locked(100))

    dispatcher = RotationEffectDispatcher(
        channel_cache=cache,
        sticky_store=sticky_store,
        sticky_handler=_sticky_handler,
        wake_handler=_wake_handler,
    )

    async def _create_and_start(uow):
        await uow.commit()
        return "started", (
            PutChannelBindingEffect(binding=binding),
            StickyBoardEffect(server_id=100, channel_id=200, rotation_id=rot_id),
            SchedulerWakeEffect(wake_kind=RotationWakeKind.PLAYTIME_BOUNDARY, wake_at_utc=_utc(7, 30)),
        )

    value, dispatch_result = await dispatcher.run_channel_mutation(server_id=100, operation=_create_and_start)
    assert value == "started"
    assert dispatch_result.ok is True
    assert dispatch_result.dispatched_channel_effects == 1
    assert dispatch_result.dispatched_sticky_effects == 1
    assert dispatch_result.dispatched_wake_effects == 1
    assert lock_held_during_sticky == [False]
    assert lock_held_during_wake == [False]
    assert cache.peek_binding(server_id=100, channel_id=200) == binding

    # Cross-server channel effect invalidates both servers and records a failure.
    async def _cross_server_bug(uow):
        await uow.commit()
        return "oops", (PutChannelBindingEffect(binding=other_binding),)

    _, mismatch_res = await dispatcher.run_channel_mutation(server_id=100, operation=_cross_server_bug)
    assert mismatch_res.ok is False
    assert cache.lookup_binding(server_id=100, channel_id=200) == (False, None)
    assert cache.lookup_binding(server_id=200, channel_id=300) == (False, None)

    # Ambiguous / post-commit failure clears sticky state for that server as well.
    sticky_entry = _sticky(server_id=100, channel_id=200, rotation_id=rot_id)
    assert cache.put_server_bindings(server_id=100, bindings=(binding,)) is True
    assert sticky_store.put(sticky_entry) is True

    async def _post_commit_boom(uow):
        await uow.commit()
        raise RuntimeError("boom after commit")

    with pytest.raises(RuntimeError, match="boom after commit"):
        await dispatcher.run_channel_mutation(server_id=100, operation=_post_commit_boom)
    assert cache.lookup_binding(server_id=100, channel_id=200) == (False, None)
    assert sticky_store.peek(channel_id=200) is None

    # Clean rollback leaves both cache and sticky store intact.
    assert cache.put_server_bindings(server_id=100, bindings=(binding,)) is True
    assert sticky_store.put(sticky_entry) is True
    with pytest.raises(ValueError, match="clean fail"):
        await dispatcher.run_channel_mutation(
            server_id=100,
            operation=AsyncMock(side_effect=ValueError("clean fail")),
        )
    assert cache.peek_binding(server_id=100, channel_id=200) == binding
    assert sticky_store.peek(channel_id=200) == sticky_entry


async def test_effect_dispatcher_uncommitted_ambiguous_retry_and_error_isolation():
    def _uow_factory():
        return SqlAlchemyRotationUnitOfWork(session_factory=make_mock_session)

    cache = RotationChannelCache(uow_factory=_uow_factory)
    sticky_store = StickyBoardStore()
    rot_id = uuid4()
    binding = _binding(server_id=100, channel_id=200, rotation_id=rot_id, status=RotationStatus.RUNNING)
    sticky_entry = _sticky(server_id=100, channel_id=200, rotation_id=rot_id)
    assert cache.put_server_bindings(server_id=100, bindings=(binding,)) is True
    assert sticky_store.put(sticky_entry) is True

    async_calls: list[str] = []

    async def _sticky_handler(_effect: StickyBoardEffect) -> None:
        async_calls.append("sticky")

    async def _wake_handler(_effect: SchedulerWakeEffect) -> None:
        async_calls.append("wake")

    dispatcher = RotationEffectDispatcher(
        channel_cache=cache,
        sticky_store=sticky_store,
        sticky_handler=_sticky_handler,
        wake_handler=_wake_handler,
    )

    # Uncommitted return with empty effects is a clean no-op.
    value, noop_res = await dispatcher.run_channel_mutation(
        server_id=100,
        operation=AsyncMock(return_value=("noop", ())),
    )
    assert value == "noop"
    assert noop_res.ok is True
    assert noop_res.dispatched_channel_effects == 0
    assert noop_res.dispatched_sticky_effects == 0
    assert noop_res.dispatched_wake_effects == 0
    assert noop_res.skipped_effects == 0
    assert cache.peek_binding(server_id=100, channel_id=200) == binding
    assert sticky_store.peek(channel_id=200) == sticky_entry

    # Uncommitted return with non-empty effects fails fast without mutating cache or dispatching async effects.
    async def _forgot_commit(_uow):
        return "oops", (
            PutChannelBindingEffect(binding=_binding(server_id=100, channel_id=201, rotation_id=rot_id)),
            StickyBoardEffect(server_id=100, channel_id=201, rotation_id=rot_id),
        )

    with pytest.raises(RuntimeError, match="Uncommitted rotation v2 mutation"):
        await dispatcher.run_channel_mutation(server_id=100, operation=_forgot_commit)
    assert cache.peek_binding(server_id=100, channel_id=200) == binding
    assert cache.peek_binding(server_id=100, channel_id=201) is None
    assert sticky_store.peek(channel_id=200) == sticky_entry
    assert async_calls == []

    # Ambiguous commit on attempt 1 followed by uncommitted return on attempt 2 invalidates cache/sticky
    # and skips all effects without raising RuntimeError or running async handlers.
    retry_attempts = 0

    def _ambiguous_first_factory():
        nonlocal retry_attempts
        retry_attempts += 1
        s = make_mock_session()
        if retry_attempts == 1:
            s.commit.side_effect = ConnectionResetError("ack lost")
        return SqlAlchemyRotationUnitOfWork(session_factory=lambda: s)

    async def _ambiguous_then_noop(uow):
        if retry_attempts == 1:
            await uow.commit()
        return "already_applied", (
            PutChannelBindingEffect(binding=binding),
            StickyBoardEffect(server_id=100, channel_id=200, rotation_id=rot_id),
        )

    retry_val, retry_res = await dispatcher.run_channel_mutation(
        server_id=100,
        operation=_ambiguous_then_noop,
        idempotent=True,
        uow_factory=_ambiguous_first_factory,
    )
    assert retry_val == "already_applied"
    assert retry_res.ok is True
    assert retry_res.skipped_effects == 2
    assert retry_res.dispatched_channel_effects == 0
    assert retry_res.dispatched_sticky_effects == 0
    assert cache.lookup_binding(server_id=100, channel_id=200) == (False, None)
    assert sticky_store.peek(channel_id=200) is None
    assert async_calls == []

    # Failing sticky_store.delete during _on_ambiguous_error never masks DB error or CancelledError.
    class _ExplodingStickyStore:
        def peek(self, *, channel_id: int) -> StickyChannelState | None:
            return None

        def peek_by_rotation(self, *, rotation_id: UUID) -> StickyChannelState | None:
            return None

        def peek_all(self, *, server_id: int | None = None) -> tuple[StickyChannelState, ...]:
            return ()

        def put(self, state: StickyChannelState, *, lifecycle_state: DbLifecycleState | None = None) -> bool:
            return True

        def record_message_seen(
            self,
            *,
            channel_id: int,
            message_id: int,
            lifecycle_state: DbLifecycleState | None = None,
        ) -> StickyChannelState | None:
            return None

        def delete(
            self,
            *,
            channel_id: int | None = None,
            rotation_id: UUID | None = None,
            server_id: int | None = None,
            lifecycle_state: DbLifecycleState | None = None,
        ) -> bool:
            raise RuntimeError("sticky delete boom")

        def clear(self, *, lifecycle_state: DbLifecycleState | None = None) -> bool:
            return True

    exploding_dispatcher = RotationEffectDispatcher(
        channel_cache=cache,
        sticky_store=_ExplodingStickyStore(),
    )

    async def _post_commit_error(uow):
        await uow.commit()
        raise ValueError("original post commit error")

    with pytest.raises(ValueError, match="original post commit error"):
        await exploding_dispatcher.run_channel_mutation(server_id=100, operation=_post_commit_error)

    with pytest.raises(asyncio.CancelledError):
        await exploding_dispatcher.run_channel_mutation(
            server_id=100,
            operation=AsyncMock(side_effect=asyncio.CancelledError()),
        )

    # Failing channel_cache inside apply_channel_effects isolates sibling effects and invalidates.
    invalidated_servers: list[int] = []

    class _FlakyChannelCache(RotationChannelCache):
        def put_binding(
            self,
            binding: CachedRotationChannelBinding,
            *,
            lifecycle_state: DbLifecycleState | None = None,
        ) -> bool:
            if binding.channel_id == 200:
                raise RuntimeError("cache put boom")
            return super().put_binding(binding, lifecycle_state=lifecycle_state)

        def invalidate_server(
            self,
            *,
            server_id: int,
            lifecycle_state: DbLifecycleState | None = None,
        ) -> bool:
            invalidated_servers.append(server_id)
            return super().invalidate_server(server_id=server_id, lifecycle_state=lifecycle_state)

    flaky_cache = _FlakyChannelCache()
    assert flaky_cache.put_server_bindings(server_id=100, bindings=()) is True
    assert flaky_cache.put_server_bindings(server_id=200, bindings=()) is True
    b2 = _binding(server_id=200, channel_id=300, rotation_id=uuid4(), status=RotationStatus.RUNNING)
    flaky_dispatcher = RotationEffectDispatcher(channel_cache=flaky_cache, sticky_store=sticky_store)
    batch_res = flaky_dispatcher.apply_channel_effects(
        (
            PutChannelBindingEffect(binding=binding),
            PutChannelBindingEffect(binding=b2),
        )
    )
    assert batch_res.ok is False
    assert batch_res.dispatched_channel_effects == 1
    assert len(batch_res.failures) == 1
    assert invalidated_servers == [100]
    assert flaky_cache.lookup_binding(server_id=100, channel_id=200) == (False, None)
    assert flaky_cache.peek_binding(server_id=200, channel_id=300) == b2


async def test_sticky_store_tracks_dynamic_db_lifecycle_state_monkeypatch(monkeypatch: pytest.MonkeyPatch):
    current_lifecycle_state: list[DbLifecycleState] = [(True, 1)]
    monkeypatch.setattr(client, "get_db_lifecycle_state", lambda: current_lifecycle_state[0])

    cache = RotationChannelCache()
    sticky_store = StickyBoardStore()
    rot_id = uuid4()
    binding = _binding(server_id=100, channel_id=200, rotation_id=rot_id, status=RotationStatus.RUNNING)
    sticky_entry = _sticky(server_id=100, channel_id=200, rotation_id=rot_id)
    assert cache.put_server_bindings(server_id=100, bindings=(binding,)) is True
    assert sticky_store.put(sticky_entry) is True

    dispatcher = RotationEffectDispatcher(channel_cache=cache, sticky_store=sticky_store)
    res = await dispatcher.dispatch(
        (SetChannelBindingStatusEffect(server_id=100, rotation_id=rot_id, status=RotationStatus.STOPPED),),
        lifecycle_state=(True, 1),
    )
    assert res.ok is True
    assert sticky_store.peek(channel_id=200) is None

    # Advancing the monkeypatched lifecycle state hides prior sticky entries and aligns with channel_cache.
    assert sticky_store.put(sticky_entry) is True
    current_lifecycle_state[0] = (True, 2)
    assert sticky_store.peek(channel_id=200) is None
    assert cache.peek_binding(server_id=100, channel_id=200) is None


def test_sort_and_merge_post_commit_effects():
    rot_id = uuid4()
    w1 = SchedulerWakeEffect(RotationWakeKind.PLAYTIME_BOUNDARY, _utc(7, 0), rot_id)
    w2 = SchedulerWakeEffect(RotationWakeKind.CHECKIN_DUE, _utc(6, 45), rot_id)
    s1 = StickyBoardEffect(server_id=100, channel_id=200, rotation_id=rot_id)
    assert sort_wake_effects((w1, w2, w1)) == (w2, w1)
    assert merge_post_commit_effects((w1, s1), (w2, s1, w1)) == (w2, w1, s1)


def test_services_rotation_v2_respects_layer_encapsulation():
    package_root = Path(__file__).resolve().parents[3] / "services" / "rotation_v2"
    for py_file in sorted(package_root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".", maxsplit=1)[0]
                    assert root not in FORBIDDEN_SERVICE_IMPORT_ROOTS, f"{py_file} imports {alias.name!r}"
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                root = node.module.split(".", maxsplit=1)[0]
                assert root not in FORBIDDEN_SERVICE_IMPORT_ROOTS, f"{py_file} imports {node.module!r}"
