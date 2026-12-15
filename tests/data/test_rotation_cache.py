import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from data import client
from data.common.errors import mark_commit_ambiguous
from data.metrics.constants import MetricName, MetricUserType
from data.party.constants import PartyAccess, PartyCategory, PartyKind
from data.party.models import Party
from data.rotation import cache as rotation_cache
from data.rotation.cache import (
    clear_rotation_channel_cache,
    delete_cached_channel_binding,
    delete_sticky_channel_state,
    get_cached_channel_binding,
    get_cached_server_channel_bindings,
    invalidate_rotation_channel_cache,
    is_rotation_channel_cache_loaded,
    load_rotation_channel_cache,
    lookup_cached_channel_binding,
    peek_cached_channel_binding,
    peek_cached_server_channel_bindings,
    peek_sticky_channel_state,
    put_cached_channel_binding,
    put_sticky_channel_state,
    record_sticky_channel_message_seen,
    run_rotation_channel_mutation,
    set_cached_rotation_status,
    sync_cached_party_channel_binding,
)
from data.rotation.constants import MAX_STICKY_CLAIMABLE_GAPS, RotationStatus
from data.rotation.executors import common as common_executors
from data.rotation.types import CachedChannelBinding, ClaimableGapDescriptor, StickyChannelState


@pytest.fixture(autouse=True)
def _clean_rotation_cache(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    clear_rotation_channel_cache()
    fake_session = MagicMock(spec=AsyncSession)

    @asynccontextmanager
    async def _fake_session_ctx() -> AsyncIterator[MagicMock]:
        yield fake_session

    monkeypatch.setattr(client, "get_session", _fake_session_ctx)
    monkeypatch.setattr(client, "get_transaction", _fake_session_ctx)
    yield
    clear_rotation_channel_cache()


def _compile_pg(statement: object) -> tuple[str, dict[str, object]]:
    compiled = statement.compile(dialect=postgresql.dialect())  # type: ignore[attr-defined]
    return " ".join(str(compiled).split()), dict(compiled.params)


def _mock_session() -> MagicMock:
    session = MagicMock(spec=AsyncSession)
    session.execute = AsyncMock()
    return session


def test_rotation_cache_dataclasses_and_validation():
    pid = uuid4()
    std = CachedChannelBinding(
        server_id=111,
        channel_id=555,
        party_id=pid,
        party_kind=PartyKind.STANDARD,
        alias="boss1",
    )
    assert std.is_rotation is False
    assert std.is_running_rotation is False

    rot_stopped = CachedChannelBinding(
        server_id=111,
        channel_id=556,
        party_id=pid,
        party_kind=PartyKind.ROTATION,
        alias="rot1",
        rotation_status=RotationStatus.STOPPED,
    )
    assert rot_stopped.is_rotation is True
    assert rot_stopped.is_running_rotation is False

    rot_running = CachedChannelBinding(
        server_id=111,
        channel_id=557,
        party_id=pid,
        party_kind=PartyKind.ROTATION,
        alias="rot2",
        rotation_status=RotationStatus.RUNNING,
    )
    assert rot_running.is_rotation is True
    assert rot_running.is_running_rotation is True

    with pytest.raises(ValueError, match="server_id"):
        CachedChannelBinding(
            server_id=0,
            channel_id=555,
            party_id=pid,
            party_kind=PartyKind.STANDARD,
            alias="boss1",
        )
    with pytest.raises(ValueError, match="channel_id"):
        CachedChannelBinding(
            server_id=111,
            channel_id=True,  # type: ignore[arg-type]
            party_id=pid,
            party_kind=PartyKind.STANDARD,
            alias="boss1",
        )
    with pytest.raises(ValueError, match="alias"):
        CachedChannelBinding(
            server_id=111,
            channel_id=555,
            party_id=pid,
            party_kind=PartyKind.STANDARD,
            alias="",
        )
    with pytest.raises(ValueError, match="rotation_status must be None"):
        CachedChannelBinding(
            server_id=111,
            channel_id=555,
            party_id=pid,
            party_kind=PartyKind.STANDARD,
            alias="boss1",
            rotation_status=RotationStatus.STOPPED,
        )
    with pytest.raises(ValueError, match="rotation_status must be set"):
        CachedChannelBinding(
            server_id=111,
            channel_id=555,
            party_id=pid,
            party_kind=PartyKind.ROTATION,
            alias="rot1",
            rotation_status=None,
        )

    offset_tz = timezone(timedelta(hours=-5))
    start_local = datetime(2026, 12, 14, 10, 0, 0, tzinfo=offset_tz)
    end_local = datetime(2026, 12, 14, 12, 0, 0, tzinfo=offset_tz)
    gap = ClaimableGapDescriptor(
        slot_id=uuid4(),
        team_name="Team 1",
        slot_name="Top",
        gap_start_utc=start_local,
        gap_end_utc=end_local,
    )
    assert gap.gap_start_utc == datetime(2026, 12, 14, 15, 0, 0, tzinfo=UTC)
    assert gap.gap_end_utc == datetime(2026, 12, 14, 17, 0, 0, tzinfo=UTC)

    with pytest.raises(ValueError, match="gap_end_utc must be after"):
        ClaimableGapDescriptor(
            slot_id=uuid4(),
            team_name="Team 1",
            slot_name="Top",
            gap_start_utc=start_local,
            gap_end_utc=start_local,
        )

    sticky = StickyChannelState(
        server_id=111,
        channel_id=555,
        rotation_id=pid,
        sticky_message_id=900,
        last_seen_message_id=901,
        claimable_gaps=(gap,),
        has_multiple_teams=False,
    )
    assert sticky.sticky_message_id == 900

    with pytest.raises(ValueError, match="sticky_message_id"):
        StickyChannelState(
            server_id=111,
            channel_id=555,
            rotation_id=pid,
            sticky_message_id=0,
            last_seen_message_id=901,
        )
    with pytest.raises(ValueError, match="cannot exceed"):
        StickyChannelState(
            server_id=111,
            channel_id=555,
            rotation_id=pid,
            sticky_message_id=900,
            last_seen_message_id=901,
            claimable_gaps=tuple(gap for _ in range(MAX_STICKY_CLAIMABLE_GAPS + 1)),
        )


async def test_rotation_channel_executors_compile_pg_sql_and_map_rows():
    session = _mock_session()
    pid_std = uuid4()
    pid_rot = uuid4()

    rows = [
        SimpleNamespace(
            server_id=111,
            channel_id=555,
            id=pid_std,
            party_kind=PartyKind.STANDARD,
            alias="boss1",
            rotation_status=None,
        ),
        SimpleNamespace(
            server_id=111,
            channel_id=556,
            id=pid_rot,
            party_kind=PartyKind.ROTATION,
            alias="rot1",
            rotation_status=RotationStatus.RUNNING,
        ),
    ]
    result = MagicMock()
    result.all.return_value = rows
    session.execute.return_value = result

    all_loaded = await common_executors.select_all_channel_bindings(session=session)
    assert len(all_loaded) == 2
    assert all_loaded[0] == CachedChannelBinding(
        server_id=111,
        channel_id=555,
        party_id=pid_std,
        party_kind=PartyKind.STANDARD,
        alias="boss1",
        rotation_status=None,
    )
    assert all_loaded[1].is_running_rotation is True

    stmt_all = session.execute.await_args.args[0]
    sql_all, params_all = _compile_pg(stmt_all)
    assert "LEFT OUTER JOIN rotations ON rotations.id = parties.id" in sql_all
    assert "WHERE parties.channel_id IS NOT NULL" in sql_all
    assert "ORDER BY parties.server_id ASC, parties.channel_id ASC" in sql_all
    assert params_all == {}

    session.execute.reset_mock()
    server_loaded = await common_executors.select_server_channel_bindings(session=session, server_id=111)
    assert len(server_loaded) == 2
    stmt_srv = session.execute.await_args.args[0]
    sql_srv, params_srv = _compile_pg(stmt_srv)
    assert "LEFT OUTER JOIN rotations ON rotations.id = parties.id" in sql_srv
    assert "parties.server_id =" in sql_srv
    assert "parties.channel_id IS NOT NULL" in sql_srv
    assert "ORDER BY parties.channel_id ASC" in sql_srv
    assert list(params_srv.values()) == [111]


async def test_load_rotation_channel_cache_authoritative_reads_and_metrics(monkeypatch: pytest.MonkeyPatch):
    metric_calls: list[tuple[int, str, MetricUserType]] = []
    monkeypatch.setattr(
        rotation_cache,
        "increment_metric",
        lambda *, server_id, metric_key, user_type: metric_calls.append((server_id, metric_key, user_type)),
    )

    std_id = uuid4()
    rot_id = uuid4()
    std_binding = CachedChannelBinding(
        server_id=111,
        channel_id=555,
        party_id=std_id,
        party_kind=PartyKind.STANDARD,
        alias="boss1",
    )
    rot_binding = CachedChannelBinding(
        server_id=111,
        channel_id=556,
        party_id=rot_id,
        party_kind=PartyKind.ROTATION,
        alias="rot1",
        rotation_status=RotationStatus.RUNNING,
    )

    select_all_mock = AsyncMock(return_value=[std_binding, rot_binding])
    select_server_mock = AsyncMock(return_value=[std_binding, rot_binding])
    monkeypatch.setattr(common_executors, "select_all_channel_bindings", select_all_mock)
    monkeypatch.setattr(common_executors, "select_server_channel_bindings", select_server_mock)

    assert is_rotation_channel_cache_loaded() is False
    assert lookup_cached_channel_binding(server_id=111, channel_id=555) == (False, None)
    assert peek_cached_channel_binding(server_id=111, channel_id=555) is None
    assert peek_cached_server_channel_bindings(server_id=111) is None

    assert await load_rotation_channel_cache() == 2
    assert is_rotation_channel_cache_loaded() is True
    assert select_all_mock.await_count == 1

    # Synchronous peeks incur zero DB reads and zero metric writes
    assert lookup_cached_channel_binding(server_id=111, channel_id=555) == (True, std_binding)
    assert lookup_cached_channel_binding(server_id=111, channel_id=556) == (True, rot_binding)
    assert lookup_cached_channel_binding(server_id=111, channel_id=999) == (True, None)
    assert lookup_cached_channel_binding(server_id=222, channel_id=999) == (True, None)
    assert peek_cached_channel_binding(server_id=111, channel_id=556) == rot_binding
    assert peek_cached_channel_binding(server_id=222, channel_id=999) is None
    assert metric_calls == []

    # Async reads hit memory and record HIT metrics without DB calls
    assert await get_cached_channel_binding(server_id=111, channel_id=556) == rot_binding
    assert await get_cached_channel_binding(server_id=222, channel_id=999) is None
    server_map = await get_cached_server_channel_bindings(server_id=111)
    assert server_map == {555: std_binding, 556: rot_binding}
    assert select_server_mock.await_count == 0
    assert metric_calls == [
        (111, MetricName.CACHE_ROTATION_CHANNEL_HIT, MetricUserType.SYSTEM),
        (222, MetricName.CACHE_ROTATION_CHANNEL_HIT, MetricUserType.SYSTEM),
        (111, MetricName.CACHE_ROTATION_CHANNEL_HIT, MetricUserType.SYSTEM),
    ]


async def test_load_rotation_channel_cache_scope_isolation_and_concurrent_mutation_invalidation(
    monkeypatch: pytest.MonkeyPatch,
):
    gen = 1
    monkeypatch.setattr(client, "is_client_initialized", lambda: True)
    monkeypatch.setattr(client, "get_client_generation", lambda: gen)

    rot_id = uuid4()
    binding_v1 = CachedChannelBinding(
        server_id=111,
        channel_id=555,
        party_id=rot_id,
        party_kind=PartyKind.ROTATION,
        alias="rot1",
        rotation_status=RotationStatus.STOPPED,
    )
    binding_v2 = CachedChannelBinding(
        server_id=111,
        channel_id=555,
        party_id=rot_id,
        party_kind=PartyKind.ROTATION,
        alias="rot1",
        rotation_status=RotationStatus.RUNNING,
    )

    # Scope change mid-load discards snapshot and preserves existing sticky state
    sticky = StickyChannelState(
        server_id=111,
        channel_id=555,
        rotation_id=rot_id,
        sticky_message_id=700,
        last_seen_message_id=700,
    )
    assert put_sticky_channel_state(state=sticky) is True

    async def _stale_select_all(*, session: AsyncSession) -> list[CachedChannelBinding]:
        del session
        nonlocal gen
        gen = 2
        return [binding_v1]

    monkeypatch.setattr(common_executors, "select_all_channel_bindings", _stale_select_all)
    assert await load_rotation_channel_cache() == 0
    assert is_rotation_channel_cache_loaded() is False
    # Scope changed to gen=2 so old gen=1 sticky state is no longer visible
    assert peek_sticky_channel_state(channel_id=555) is None

    # Concurrent mutation during load_all marks touched server dirty while leaving untouched servers clean
    load_started = asyncio.Event()
    load_release = asyncio.Event()
    other_binding = CachedChannelBinding(
        server_id=222,
        channel_id=666,
        party_id=uuid4(),
        party_kind=PartyKind.STANDARD,
        alias="other",
    )

    async def _slow_select_all(*, session: AsyncSession) -> list[CachedChannelBinding]:
        del session
        load_started.set()
        await load_release.wait()
        return [binding_v1, other_binding]

    monkeypatch.setattr(common_executors, "select_all_channel_bindings", _slow_select_all)
    select_server_mock = AsyncMock(return_value=[binding_v2])
    monkeypatch.setattr(common_executors, "select_server_channel_bindings", select_server_mock)

    load_task = asyncio.create_task(load_rotation_channel_cache())
    await load_started.wait()

    await run_rotation_channel_mutation(
        server_id=111,
        operation=AsyncMock(return_value=binding_v2),
        on_commit=lambda res, scope: put_cached_channel_binding(binding=res, scope=scope),
    )

    load_release.set()
    assert await load_task == 2
    assert lookup_cached_channel_binding(server_id=111, channel_id=555) == (False, None)
    assert lookup_cached_channel_binding(server_id=222, channel_id=666) == (True, other_binding)

    # Async read on dirty server 111 reloads fresh state from DB
    loaded = await get_cached_channel_binding(server_id=111, channel_id=555)
    assert loaded == binding_v2
    assert select_server_mock.await_count == 1
    assert lookup_cached_channel_binding(server_id=111, channel_id=555) == (True, binding_v2)


async def test_write_through_mutations_and_sticky_state_lifecycle(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(common_executors, "select_all_channel_bindings", AsyncMock(return_value=[]))
    assert await load_rotation_channel_cache() == 0

    rot_id = uuid4()
    binding = CachedChannelBinding(
        server_id=111,
        channel_id=555,
        party_id=rot_id,
        party_kind=PartyKind.ROTATION,
        alias="rot1",
        rotation_status=RotationStatus.RUNNING,
    )
    assert put_cached_channel_binding(binding=binding) is True
    assert peek_cached_channel_binding(server_id=111, channel_id=555) == binding

    sticky = StickyChannelState(
        server_id=111,
        channel_id=555,
        rotation_id=rot_id,
        sticky_message_id=900,
        last_seen_message_id=900,
    )
    assert put_sticky_channel_state(state=sticky) is True
    assert peek_sticky_channel_state(channel_id=555) == sticky

    # Moving rotation to a new channel drops old channel binding and old sticky state
    moved = CachedChannelBinding(
        server_id=111,
        channel_id=556,
        party_id=rot_id,
        party_kind=PartyKind.ROTATION,
        alias="rot1",
        rotation_status=RotationStatus.RUNNING,
    )
    assert put_cached_channel_binding(binding=moved) is True
    assert peek_cached_channel_binding(server_id=111, channel_id=555) is None
    assert peek_cached_channel_binding(server_id=111, channel_id=556) == moved
    assert peek_sticky_channel_state(channel_id=555) is None

    # Updating the same running rotation on the same channel preserves its sticky state
    moved_sticky = StickyChannelState(
        server_id=111,
        channel_id=556,
        rotation_id=rot_id,
        sticky_message_id=905,
        last_seen_message_id=905,
    )
    assert put_sticky_channel_state(state=moved_sticky) is True
    assert (
        put_cached_channel_binding(
            binding=CachedChannelBinding(
                server_id=111,
                channel_id=556,
                party_id=rot_id,
                party_kind=PartyKind.ROTATION,
                alias="rot1_new",
                rotation_status=RotationStatus.RUNNING,
            )
        )
        is True
    )
    assert peek_sticky_channel_state(channel_id=556) == moved_sticky

    # Rebinding the channel to a different running rotation clears the old rotation's sticky state
    other_rot_id = uuid4()
    assert (
        put_cached_channel_binding(
            binding=CachedChannelBinding(
                server_id=111,
                channel_id=556,
                party_id=other_rot_id,
                party_kind=PartyKind.ROTATION,
                alias="rot2",
                rotation_status=RotationStatus.RUNNING,
            )
        )
        is True
    )
    assert peek_sticky_channel_state(channel_id=556) is None

    # Rebinding from a running rotation to a stopped rotation or standard party clears sticky state
    assert (
        put_sticky_channel_state(
            state=StickyChannelState(
                server_id=111,
                channel_id=556,
                rotation_id=other_rot_id,
                sticky_message_id=906,
                last_seen_message_id=906,
            )
        )
        is True
    )
    assert (
        put_cached_channel_binding(
            binding=CachedChannelBinding(
                server_id=111,
                channel_id=556,
                party_id=uuid4(),
                party_kind=PartyKind.ROTATION,
                alias="rot3",
                rotation_status=RotationStatus.STOPPED,
            )
        )
        is True
    )
    assert peek_sticky_channel_state(channel_id=556) is None

    assert (
        put_sticky_channel_state(
            state=StickyChannelState(
                server_id=111,
                channel_id=556,
                rotation_id=other_rot_id,
                sticky_message_id=907,
                last_seen_message_id=907,
            )
        )
        is True
    )
    assert (
        put_cached_channel_binding(
            binding=CachedChannelBinding(
                server_id=111,
                channel_id=556,
                party_id=uuid4(),
                party_kind=PartyKind.STANDARD,
                alias="std1",
            )
        )
        is True
    )
    assert peek_sticky_channel_state(channel_id=556) is None

    # Restore rot_id on channel 556 for subsequent assertions
    assert put_cached_channel_binding(binding=moved) is True

    # Stopping rotation updates cached status and clears sticky state
    assert (
        put_sticky_channel_state(
            state=StickyChannelState(
                server_id=111,
                channel_id=556,
                rotation_id=rot_id,
                sticky_message_id=910,
                last_seen_message_id=910,
            )
        )
        is True
    )
    assert set_cached_rotation_status(server_id=111, rotation_id=rot_id, status=RotationStatus.STOPPED) is True
    updated = peek_cached_channel_binding(server_id=111, channel_id=556)
    assert updated is not None and updated.rotation_status is RotationStatus.STOPPED
    assert peek_sticky_channel_state(channel_id=556) is None

    # sync_cached_party_channel_binding preserves cached rotation_status on alias rename
    renamed_rot_party = Party(
        id=rot_id,
        server_id=111,
        name="Rot One",
        alias="rotnew",
        category=PartyCategory.TRAINING,
        access=PartyAccess.PUBLIC,
        party_kind=PartyKind.ROTATION,
        channel_id=556,
        created_by=222,
    )
    assert sync_cached_party_channel_binding(party=renamed_rot_party) is True
    renamed_entry = peek_cached_channel_binding(server_id=111, channel_id=556)
    assert renamed_entry is not None
    assert renamed_entry.alias == "rotnew"
    assert renamed_entry.rotation_status is RotationStatus.STOPPED

    # Unknown rotation status on authoritative cache invalidates server safely
    unknown_rot_party = Party(
        id=uuid4(),
        server_id=111,
        name="Unknown Rot",
        alias="rotunk",
        category=PartyCategory.TRAINING,
        access=PartyAccess.PUBLIC,
        party_kind=PartyKind.ROTATION,
        channel_id=557,
        created_by=222,
    )
    assert sync_cached_party_channel_binding(party=unknown_rot_party) is False
    assert lookup_cached_channel_binding(server_id=111, channel_id=556) == (False, None)

    # Reload and test delete_cached_channel_binding and error invalidation
    assert await load_rotation_channel_cache() == 0
    assert put_cached_channel_binding(binding=moved) is True
    assert delete_cached_channel_binding(server_id=111, party_id=rot_id) is True
    assert peek_cached_channel_binding(server_id=111, channel_id=556) is None
    assert delete_cached_channel_binding(server_id=111, party_id=rot_id) is False
    with pytest.raises(ValueError, match="Either party_id or channel_id"):
        delete_cached_channel_binding(server_id=111)

    # Clean rollback preserves bindings and sticky state; ambiguous error invalidates both
    assert put_cached_channel_binding(binding=moved) is True
    assert (
        put_sticky_channel_state(
            state=StickyChannelState(
                server_id=111,
                channel_id=556,
                rotation_id=rot_id,
                sticky_message_id=920,
                last_seen_message_id=920,
            )
        )
        is True
    )
    with pytest.raises(RuntimeError, match="clean rollback"):
        await run_rotation_channel_mutation(
            server_id=111,
            operation=AsyncMock(side_effect=RuntimeError("clean rollback")),
            on_commit=lambda _res, _scope: None,
        )
    assert peek_cached_channel_binding(server_id=111, channel_id=556) == moved
    assert peek_sticky_channel_state(channel_id=556) is not None

    with pytest.raises(ConnectionResetError, match="ack lost"):
        await run_rotation_channel_mutation(
            server_id=111,
            operation=AsyncMock(side_effect=mark_commit_ambiguous(ConnectionResetError("ack lost"))),
            on_commit=lambda _res, _scope: None,
        )
    assert lookup_cached_channel_binding(server_id=111, channel_id=556) == (False, None)
    assert peek_sticky_channel_state(channel_id=556) is None

    # invalidate_rotation_channel_cache also clears sticky state
    assert await load_rotation_channel_cache() == 0
    assert put_sticky_channel_state(state=sticky) is True
    assert invalidate_rotation_channel_cache(server_id=111) is True
    assert peek_sticky_channel_state(channel_id=555) is None


def test_sticky_channel_message_tracking_and_deletion():
    rot_id = uuid4()
    sticky = StickyChannelState(
        server_id=111,
        channel_id=555,
        rotation_id=rot_id,
        sticky_message_id=900,
        last_seen_message_id=900,
    )

    # Untracked channels exit in O(1) returning None
    assert record_sticky_channel_message_seen(channel_id=555, message_id=905) is None

    assert put_sticky_channel_state(state=sticky) is True
    # Own sticky message or older message IDs do not advance last_seen_message_id
    assert record_sticky_channel_message_seen(channel_id=555, message_id=900) == sticky
    assert record_sticky_channel_message_seen(channel_id=555, message_id=899) == sticky

    advanced = record_sticky_channel_message_seen(channel_id=555, message_id=905)
    assert advanced is not None
    assert advanced.last_seen_message_id == 905
    assert peek_sticky_channel_state(channel_id=555) == advanced

    with pytest.raises(ValueError, match="message_id"):
        record_sticky_channel_message_seen(channel_id=555, message_id=0)
    with pytest.raises(ValueError, match="At least one"):
        delete_sticky_channel_state()

    assert delete_sticky_channel_state(rotation_id=rot_id) is True
    assert peek_sticky_channel_state(channel_id=555) is None
    assert delete_sticky_channel_state(channel_id=555) is False

    # Re-adding and clearing whole cache removes sticky state
    assert put_sticky_channel_state(state=sticky) is True
    clear_rotation_channel_cache()
    assert peek_sticky_channel_state(channel_id=555) is None
