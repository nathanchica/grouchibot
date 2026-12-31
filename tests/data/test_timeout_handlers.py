import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from data import client
from data.common.errors import mark_commit_ambiguous
from data.timeout import cache as timeout_cache
from data.timeout import executors
from data.timeout.cache import (
    clear_user_timeout_cache,
    invalidate_user_timeout_cache,
    load_user_timeout_cache,
)
from data.timeout.models import UserTimeout
from data.timeout.mutation_handlers import handle_delete_expired_user_timeouts
from data.timeout.mutations import delete_expired_user_timeouts, delete_user_timeout, update_user_timeout
from data.timeout.queries import get_user_timeout, get_user_timeouts
from tests.data.helpers import await_kwargs


@pytest.fixture(autouse=True)
def _clean_timeout_cache(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    clear_user_timeout_cache()

    @asynccontextmanager
    async def _fake_session_ctx() -> AsyncIterator[MagicMock]:
        yield MagicMock()

    monkeypatch.setattr(client, "get_session", _fake_session_ctx)
    monkeypatch.setattr(client, "get_transaction", _fake_session_ctx)
    yield
    clear_user_timeout_cache()


async def test_get_user_timeout_uses_cache_and_filters_expired(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    active = UserTimeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        created_at=t0,
        expires_at=t0 + timedelta(minutes=10),
    )
    select_server_mock = AsyncMock(return_value=[active])
    select_one_mock = AsyncMock(return_value=active)
    monkeypatch.setattr(executors, "select_server_timeouts", select_server_mock)
    monkeypatch.setattr(executors, "select_user_timeout", select_one_mock)

    first = await get_user_timeout(server_id=111, user_id=222, curr_time=t0)
    second = await get_user_timeout(server_id=111, user_id=222, curr_time=t0 + timedelta(seconds=30))
    assert first is not None and first.expires_at == active.expires_at
    assert second is not None and second is not first
    assert select_server_mock.await_count == 1
    assert await_kwargs(select_server_mock)["curr_time"] == t0
    assert select_one_mock.await_count == 0

    # Once curr_time passes expiration, cache hit still returns None without hitting DB again
    later = t0 + timedelta(minutes=10)
    assert await get_user_timeout(server_id=111, user_id=222, curr_time=later) is None
    assert select_server_mock.await_count == 1

    # include_expired bypasses cache and reads expired row
    expired = await get_user_timeout(server_id=111, user_id=222, curr_time=later, include_expired=True)
    assert expired is active
    assert select_one_mock.await_count == 1
    assert await_kwargs(select_one_mock)["curr_time"] == later
    assert await_kwargs(select_one_mock)["include_expired"] is True


async def test_get_user_timeouts_filters_active_by_default(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    expired = UserTimeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        created_at=t0 - timedelta(hours=1),
        expires_at=t0,
    )
    active = UserTimeout(
        server_id=111,
        user_id=444,
        moderator_id=333,
        created_at=t0,
        expires_at=t0 + timedelta(minutes=5),
    )
    select_server_mock = AsyncMock(return_value=[expired, active])
    monkeypatch.setattr(executors, "select_server_timeouts", select_server_mock)

    only_active = await get_user_timeouts(server_id=111, curr_time=t0)
    assert [(row.user_id, row.expires_at) for row in only_active] == [(444, active.expires_at)]
    assert await_kwargs(select_server_mock)["curr_time"] == t0
    assert await_kwargs(select_server_mock)["include_expired"] is False

    # Repeat active query hits cache without re-reading DB; include_expired=True and use_cache=False query DB
    assert [(row.user_id, row.expires_at) for row in await get_user_timeouts(server_id=111, curr_time=t0)] == [
        (444, active.expires_at)
    ]
    assert select_server_mock.await_count == 1

    all_rows = await get_user_timeouts(server_id=111, curr_time=t0, include_expired=True)
    assert all_rows == [expired, active]
    assert await_kwargs(select_server_mock)["curr_time"] == t0
    assert await_kwargs(select_server_mock)["include_expired"] is True

    uncached_active = await get_user_timeouts(server_id=111, curr_time=t0, use_cache=False)
    assert uncached_active == [active]
    assert select_server_mock.await_count == 3


async def test_update_delete_and_prune_timeouts(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    saved = UserTimeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        created_at=t0,
        expires_at=t0 + timedelta(minutes=15),
    )
    select_server_mock = AsyncMock(return_value=[])
    upsert_mock = AsyncMock(return_value=saved)
    delete_mock = AsyncMock(return_value=saved)
    prune_mock = AsyncMock(return_value=3)
    monkeypatch.setattr(executors, "select_server_timeouts", select_server_mock)
    monkeypatch.setattr(executors, "upsert_user_timeout_row", upsert_mock)
    monkeypatch.setattr(executors, "delete_user_timeout_row", delete_mock)
    monkeypatch.setattr(executors, "delete_expired_user_timeout_rows", prune_mock)

    with pytest.raises(ValueError, match="must be different"):
        await update_user_timeout(
            server_id=111,
            user_id=222,
            moderator_id=222,
            expires_at=t0 + timedelta(minutes=5),
            curr_time=t0,
        )
    with pytest.raises(ValueError, match="in the future"):
        await update_user_timeout(
            server_id=111,
            user_id=222,
            moderator_id=333,
            expires_at=t0,
            curr_time=t0,
        )

    # Warm cache with empty state
    assert await get_user_timeout(server_id=111, user_id=222, curr_time=t0) is None
    assert select_server_mock.await_count == 1

    res = await update_user_timeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        expires_at=t0 + timedelta(minutes=15),
        curr_time=t0,
    )
    assert res is saved
    upsert_mock.assert_awaited_once()
    assert await_kwargs(upsert_mock)["expires_at"] == t0 + timedelta(minutes=15)
    assert await_kwargs(upsert_mock)["curr_time"] == t0

    # Write-through updates cached map in place without re-reading DB
    select_server_mock.return_value = [saved]
    loaded = await get_user_timeout(server_id=111, user_id=222, curr_time=t0)
    assert loaded is not None and loaded.user_id == 222
    assert select_server_mock.await_count == 1

    removed = await delete_user_timeout(server_id=111, user_id=222, curr_time=t0)
    assert removed is saved
    assert await_kwargs(delete_mock)["curr_time"] == t0
    assert await_kwargs(delete_mock)["include_expired"] is False

    # Write-through delete removes user from cached map without re-reading DB
    select_server_mock.return_value = []
    assert await get_user_timeout(server_id=111, user_id=222, curr_time=t0) is None
    assert select_server_mock.await_count == 1

    # Prune keeps cached servers warm while removing expired rows
    assert await delete_expired_user_timeouts(curr_time=t0) == 3
    prune_mock.assert_awaited_once()
    assert await_kwargs(prune_mock)["curr_time"] == t0
    await get_user_timeout(server_id=111, user_id=222, curr_time=t0)
    assert select_server_mock.await_count == 1

    # Writing to an uncached server does NOT fabricate a partial cached map
    clear_user_timeout_cache()
    assert timeout_cache.delete_cached_user_timeout(server_id=111, user_id=222) is False
    await update_user_timeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        expires_at=t0 + timedelta(minutes=15),
        curr_time=t0,
    )
    select_server_mock.return_value = [saved]
    assert (await get_user_timeout(server_id=111, user_id=222, curr_time=t0)) is not None
    assert select_server_mock.await_count == 2

    # Deleting an absent user in a cached fallback map returns False without mutating
    assert timeout_cache.delete_cached_user_timeout(server_id=111, user_id=999) is False

    # Clean rollback preserves cache (does not cause extra DB read)
    monkeypatch.setattr(executors, "upsert_user_timeout_row", AsyncMock(side_effect=RuntimeError("tx boom")))
    with pytest.raises(RuntimeError, match="tx boom"):
        await update_user_timeout(
            server_id=111,
            user_id=222,
            moderator_id=333,
            expires_at=t0 + timedelta(minutes=15),
            curr_time=t0,
        )
    assert (await get_user_timeout(server_id=111, user_id=222, curr_time=t0)) is not None
    assert select_server_mock.await_count == 2

    # Ambiguous commit error invalidates cache so next read reloads from DB
    monkeypatch.setattr(
        executors,
        "upsert_user_timeout_row",
        AsyncMock(side_effect=mark_commit_ambiguous(ConnectionResetError("commit ack dropped"))),
    )
    with pytest.raises(ConnectionResetError, match="commit ack dropped"):
        await update_user_timeout(
            server_id=111,
            user_id=222,
            moderator_id=333,
            expires_at=t0 + timedelta(minutes=15),
            curr_time=t0,
        )
    await get_user_timeout(server_id=111, user_id=222, curr_time=t0)
    assert select_server_mock.await_count == 3


async def test_get_user_timeout_clones_only_matching_entry_and_prune_forwards_curr_time(
    monkeypatch: pytest.MonkeyPatch,
):
    t1 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    first_timeout = UserTimeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        created_at=t1,
        expires_at=t1 + timedelta(minutes=10),
    )
    second_timeout = UserTimeout(
        server_id=111,
        user_id=444,
        moderator_id=333,
        created_at=t1,
        expires_at=t1 + timedelta(minutes=20),
    )
    select_server_mock = AsyncMock(return_value=[first_timeout, second_timeout])
    monkeypatch.setattr(executors, "select_server_timeouts", select_server_mock)

    clone_spy = MagicMock(side_effect=timeout_cache.clone_user_timeout)
    monkeypatch.setattr(timeout_cache, "clone_user_timeout", clone_spy)

    loaded = await get_user_timeout(server_id=111, user_id=222, curr_time=t1)
    assert loaded is not None and loaded.user_id == 222
    assert clone_spy.call_count == 1

    # Later curr_time hits cache without re-querying DB and still filters expired entries accurately
    assert await get_user_timeout(server_id=111, user_id=222, curr_time=t1 + timedelta(minutes=10)) is None
    loaded_second = await get_user_timeout(server_id=111, user_id=444, curr_time=t1 + timedelta(minutes=10))
    assert loaded_second is not None and loaded_second.user_id == 444
    assert select_server_mock.await_count == 1

    # Verify delete_expired_user_timeouts forwards curr_time cleanly
    observed: list[datetime] = []

    async def _fake_prune(*, session, curr_time):
        del session
        observed.append(curr_time)
        return 1

    monkeypatch.setattr(executors, "delete_expired_user_timeout_rows", AsyncMock(side_effect=_fake_prune))
    assert await delete_expired_user_timeouts(curr_time=t1) == 1
    assert observed == [t1]


async def test_cached_timeout_accessors_filter_expired_entries_before_cloning(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    short_timeout = UserTimeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        created_at=t0,
        expires_at=t0 + timedelta(minutes=5),
    )
    long_timeout = UserTimeout(
        server_id=111,
        user_id=444,
        moderator_id=333,
        created_at=t0,
        expires_at=t0 + timedelta(minutes=15),
    )
    monkeypatch.setattr(executors, "select_server_timeouts", AsyncMock(return_value=[short_timeout, long_timeout]))

    clone_spy = MagicMock(side_effect=timeout_cache.clone_user_timeout)
    monkeypatch.setattr(timeout_cache, "clone_user_timeout", clone_spy)

    # Warm cache at t0
    initial_map = await timeout_cache.get_cached_server_timeouts(server_id=111, curr_time=t0)
    assert set(initial_map) == {222, 444}
    assert clone_spy.call_count == 2

    # Advance to t0 + 5m: short_timeout has expired inside the cache TTL window
    clone_spy.reset_mock()
    t_later = t0 + timedelta(minutes=5)
    active_map = await timeout_cache.get_cached_server_timeouts(server_id=111, curr_time=t_later)
    assert set(active_map) == {444}
    assert clone_spy.call_count == 1

    clone_spy.reset_mock()
    assert await timeout_cache.get_cached_user_timeout(server_id=111, user_id=222, curr_time=t_later) is None
    clone_spy.assert_not_called()


async def test_timeout_cache_invalidation_blocks_stale_fallback_populate(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    stale_timeout = UserTimeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        created_at=t0,
        expires_at=t0 + timedelta(minutes=10),
    )
    fresh_timeout = UserTimeout(
        server_id=111,
        user_id=444,
        moderator_id=333,
        created_at=t0,
        expires_at=t0 + timedelta(minutes=20),
    )
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def _slow_select(*, session, server_id, curr_time, include_expired):
        del session, server_id, curr_time, include_expired
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
            return [stale_timeout]
        return [fresh_timeout]

    monkeypatch.setattr(executors, "select_server_timeouts", _slow_select)

    assert invalidate_user_timeout_cache(server_id=111) is False

    inflight_task = asyncio.create_task(timeout_cache.get_cached_user_timeout(server_id=111, user_id=222, curr_time=t0))
    await started.wait()

    # Invalidating while unpreloaded fallback read is mid-flight bumps generation so stale data is not cached
    assert invalidate_user_timeout_cache(server_id=111) is False
    release.set()

    loaded_during_race = await inflight_task
    assert loaded_during_race is not None and loaded_during_race.user_id == 222

    # Next read must hit DB again and return fresh state rather than stale data
    loaded_after = await timeout_cache.get_cached_user_timeout(server_id=111, user_id=444, curr_time=t0)
    assert loaded_after is not None and loaded_after.user_id == 444
    assert calls == 2

    # Normal cached entry invalidates True then False
    assert invalidate_user_timeout_cache(server_id=111) is True
    assert invalidate_user_timeout_cache(server_id=111) is False


async def test_timeout_handlers_normalize_and_validate_curr_time(monkeypatch: pytest.MonkeyPatch):
    expected_utc = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    naive = datetime(2026, 12, 7, 12, 0, 0)
    pst = datetime(2026, 12, 7, 4, 0, 0, tzinfo=timezone(timedelta(hours=-8)))
    expires_naive = datetime(2026, 12, 7, 12, 10, 0)
    saved = UserTimeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        created_at=expected_utc,
        expires_at=expected_utc + timedelta(minutes=10),
    )

    select_server_mock = AsyncMock(return_value=[saved])
    select_one_mock = AsyncMock(return_value=saved)
    upsert_mock = AsyncMock(return_value=saved)
    delete_mock = AsyncMock(return_value=saved)
    prune_mock = AsyncMock(return_value=2)
    monkeypatch.setattr(executors, "select_server_timeouts", select_server_mock)
    monkeypatch.setattr(executors, "select_user_timeout", select_one_mock)
    monkeypatch.setattr(executors, "upsert_user_timeout_row", upsert_mock)
    monkeypatch.setattr(executors, "delete_user_timeout_row", delete_mock)
    monkeypatch.setattr(executors, "delete_expired_user_timeout_rows", prune_mock)

    loaded = await get_user_timeout(server_id=111, user_id=222, curr_time=naive)
    assert loaded is not None
    assert await_kwargs(select_server_mock)["curr_time"] == expected_utc

    assert await get_user_timeout(server_id=111, user_id=222, curr_time=pst, use_cache=False) is saved
    assert await_kwargs(select_one_mock)["curr_time"] == expected_utc

    listed = await get_user_timeouts(server_id=111, curr_time=naive)
    assert len(listed) == 1 and listed[0].user_id == 222
    assert await_kwargs(select_server_mock)["curr_time"] == expected_utc

    await update_user_timeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        expires_at=expires_naive,
        curr_time=pst,
    )
    assert await_kwargs(upsert_mock)["curr_time"] == expected_utc
    assert await_kwargs(upsert_mock)["expires_at"] == expected_utc + timedelta(minutes=10)

    await delete_user_timeout(server_id=111, user_id=222, curr_time=pst)
    assert await_kwargs(delete_mock)["curr_time"] == expected_utc

    assert await delete_expired_user_timeouts(curr_time=naive) == 2
    assert await_kwargs(prune_mock)["curr_time"] == expected_utc

    for fn in (
        lambda: get_user_timeout(server_id=111, user_id=222, curr_time="bad"),  # type: ignore[arg-type]
        lambda: get_user_timeouts(server_id=111, curr_time="bad"),  # type: ignore[arg-type]
        lambda: update_user_timeout(
            server_id=111,
            user_id=222,
            moderator_id=333,
            expires_at=expected_utc + timedelta(minutes=5),
            curr_time="bad",  # type: ignore[arg-type]
        ),
        lambda: delete_user_timeout(server_id=111, user_id=222, curr_time="bad"),  # type: ignore[arg-type]
        lambda: delete_expired_user_timeouts(curr_time="bad"),  # type: ignore[arg-type]
    ):
        with pytest.raises(ValidationError):
            await fn()


async def test_timeout_cache_waiter_survives_leader_timeout(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    expected = UserTimeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        created_at=t0,
        expires_at=t0 + timedelta(minutes=10),
    )
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def _slow_select(*, session, server_id, curr_time, include_expired):
        del session, server_id, curr_time, include_expired
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return [expected]

    monkeypatch.setattr(executors, "select_server_timeouts", _slow_select)

    leader = asyncio.create_task(
        asyncio.wait_for(timeout_cache.get_cached_user_timeout(server_id=111, user_id=222, curr_time=t0), timeout=0.02)
    )
    await started.wait()

    waiter = asyncio.create_task(timeout_cache.get_cached_user_timeout(server_id=111, user_id=222, curr_time=t0))
    await asyncio.sleep(0)

    with pytest.raises(TimeoutError):
        await leader

    release.set()
    waiter_result = await waiter
    assert waiter_result is not None and waiter_result.user_id == 222

    # Waiter recovered after leader cancellation and populated the cache (no 3rd DB call)
    cached_hit = await timeout_cache.get_cached_user_timeout(server_id=111, user_id=222, curr_time=t0)
    assert cached_hit is not None and cached_hit.user_id == 222
    assert calls == 2


async def test_timeout_cache_reloads_when_queried_with_earlier_curr_time(monkeypatch: pytest.MonkeyPatch):
    t1 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    t2 = t1 + timedelta(minutes=5)
    expiring_between = UserTimeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        created_at=t1 - timedelta(minutes=5),
        expires_at=t1 + timedelta(minutes=2),
    )

    async def _select(*, session, server_id, curr_time, include_expired):
        del session, server_id, include_expired
        if curr_time < expiring_between.expires_at:
            return [expiring_between]
        return []

    select_mock = AsyncMock(side_effect=_select)
    monkeypatch.setattr(executors, "select_server_timeouts", select_mock)

    # Warm cache at t2 (expiring_between is already expired at t2, so cached map is empty)
    assert await timeout_cache.get_cached_user_timeout(server_id=111, user_id=222, curr_time=t2) is None
    assert select_mock.await_count == 1

    # Querying with t1 < t2 must bypass the narrower t2 cache entry and reload
    earlier_hit = await timeout_cache.get_cached_user_timeout(server_id=111, user_id=222, curr_time=t1)
    assert earlier_hit is not None and earlier_hit.user_id == 222
    assert select_mock.await_count == 2

    # Subsequent query at t2 can now reuse the broader t1 cache entry without hitting DB again
    assert await timeout_cache.get_cached_user_timeout(server_id=111, user_id=222, curr_time=t2) is None
    assert select_mock.await_count == 2


async def test_load_user_timeout_cache_authoritative_reads_prune_and_dirty_recovery(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    active_111 = UserTimeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        created_at=t0,
        expires_at=t0 + timedelta(minutes=10),
    )
    active_444 = UserTimeout(
        server_id=444,
        user_id=555,
        moderator_id=333,
        created_at=t0,
        expires_at=t0 + timedelta(minutes=20),
    )
    select_all_mock = AsyncMock(return_value=[active_111, active_444])
    select_server_mock = AsyncMock(return_value=[active_111])
    monkeypatch.setattr(executors, "select_all_active_user_timeouts", select_all_mock)
    monkeypatch.setattr(executors, "select_server_timeouts", select_server_mock)

    assert timeout_cache.is_user_timeout_cache_loaded() is False
    assert await load_user_timeout_cache(curr_time=t0) == 2
    assert timeout_cache.is_user_timeout_cache_loaded() is True
    select_all_mock.assert_awaited_once()

    # Populated and empty servers both serve get_user_timeout and get_user_timeouts with zero DB reads
    loaded_111 = await get_user_timeout(server_id=111, user_id=222, curr_time=t0)
    assert loaded_111 is not None and loaded_111.expires_at == active_111.expires_at
    assert await get_user_timeout(server_id=999, user_id=222, curr_time=t0) is None
    assert [row.user_id for row in await get_user_timeouts(server_id=444, curr_time=t0)] == [555]
    assert await get_user_timeouts(server_id=999, curr_time=t0) == []
    select_server_mock.assert_not_awaited()

    # Dynamic expiration works without DB reads
    assert await get_user_timeout(server_id=111, user_id=222, curr_time=t0 + timedelta(minutes=10)) is None
    select_server_mock.assert_not_awaited()

    # Historical query earlier than startup load time safely falls back without corrupting active cache
    assert await get_user_timeout(server_id=111, user_id=222, curr_time=t0 - timedelta(minutes=1)) is not None
    select_server_mock.assert_awaited_once()

    # In-memory prune empties expired server 111 map and advances its loaded_at while keeping server 444 intact
    prune_time = t0 + timedelta(minutes=10)
    assert timeout_cache.prune_cached_expired_user_timeouts(curr_time=prune_time) == 1
    found_111, entry_111 = timeout_cache._user_timeout_cache.peek(111)
    assert found_111 is True and entry_111 is not None
    assert entry_111.timeouts == {}
    assert entry_111.loaded_at == prune_time
    found_444, entry_444 = timeout_cache._user_timeout_cache.peek(444)
    assert found_444 is True and entry_444 is not None
    assert set(entry_444.timeouts) == {555}

    # Post-prune query at prune_time hits RAM, while historical query between t0 and prune_time falls back to DB
    select_server_mock.reset_mock()
    assert await get_user_timeout(server_id=111, user_id=222, curr_time=prune_time) is None
    select_server_mock.assert_not_awaited()
    assert await get_user_timeout(server_id=111, user_id=222, curr_time=t0 + timedelta(minutes=5)) is not None
    select_server_mock.assert_awaited_once()

    # Ambiguous commit error marks only failing server 444 dirty; other servers remain authoritative
    select_server_mock.reset_mock()
    select_server_mock.return_value = []
    monkeypatch.setattr(
        executors,
        "delete_user_timeout_row",
        AsyncMock(side_effect=mark_commit_ambiguous(ConnectionResetError("commit dropped"))),
    )
    with pytest.raises(ConnectionResetError):
        await delete_user_timeout(server_id=444, user_id=555, curr_time=t0)

    assert await get_user_timeout(server_id=999, user_id=222, curr_time=t0) is None
    select_server_mock.assert_not_awaited()

    assert await get_user_timeout(server_id=444, user_id=555, curr_time=t0) is None
    select_server_mock.assert_awaited_once()


async def test_timeout_mutations_serialize_per_server_and_guard_scope_changes(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    current_lifecycle_state = (True, 1)
    monkeypatch.setattr(client, "get_db_lifecycle_state", lambda: current_lifecycle_state)
    monkeypatch.setattr(executors, "select_all_active_user_timeouts", AsyncMock(return_value=[]))
    await load_user_timeout_cache(curr_time=t0)

    # Concurrent updates for the same server_id execute serially via KeyedAsyncLock
    first_expires = t0 + timedelta(minutes=10)
    second_expires = t0 + timedelta(minutes=30)
    first_in_tx = asyncio.Event()
    release_first = asyncio.Event()
    order: list[str] = []

    async def _ordered_upsert(*, session, server_id, user_id, moderator_id, expires_at, curr_time):
        del session
        label = "first" if expires_at == first_expires else "second"
        order.append(f"start:{label}")
        if label == "first":
            first_in_tx.set()
            await release_first.wait()
        order.append(f"end:{label}")
        return UserTimeout(
            server_id=server_id,
            user_id=user_id,
            moderator_id=moderator_id,
            created_at=curr_time,
            expires_at=expires_at,
        )

    monkeypatch.setattr(executors, "upsert_user_timeout_row", _ordered_upsert)
    t_first = asyncio.create_task(
        update_user_timeout(server_id=111, user_id=222, moderator_id=333, expires_at=first_expires, curr_time=t0)
    )
    await first_in_tx.wait()
    t_second = asyncio.create_task(
        update_user_timeout(server_id=111, user_id=222, moderator_id=333, expires_at=second_expires, curr_time=t0)
    )
    await asyncio.sleep(0)
    assert order == ["start:first"]

    release_first.set()
    await asyncio.gather(t_first, t_second)
    assert order == ["start:first", "end:first", "start:second", "end:second"]
    final_cached = await get_user_timeout(server_id=111, user_id=222, curr_time=t0)
    assert final_cached is not None and final_cached.expires_at == second_expires

    # Mutations started in an old lifecycle state must not mutate or invalidate a new lifecycle state's cache
    clear_user_timeout_cache()
    old_timeout = UserTimeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        created_at=t0,
        expires_at=t0 + timedelta(minutes=10),
    )
    new_scope_timeout = UserTimeout(
        server_id=111,
        user_id=444,
        moderator_id=333,
        created_at=t0,
        expires_at=t0 + timedelta(minutes=20),
    )

    upsert_started = asyncio.Event()
    upsert_release = asyncio.Event()

    async def _slow_upsert(*, session, server_id, user_id, moderator_id, expires_at, curr_time):
        del session, server_id, user_id, moderator_id, expires_at, curr_time
        upsert_started.set()
        await upsert_release.wait()
        return old_timeout

    monkeypatch.setattr(executors, "upsert_user_timeout_row", _slow_upsert)
    upsert_task = asyncio.create_task(
        update_user_timeout(
            server_id=111,
            user_id=222,
            moderator_id=333,
            expires_at=t0 + timedelta(minutes=10),
            curr_time=t0,
        )
    )
    await upsert_started.wait()

    current_lifecycle_state = (True, 2)
    monkeypatch.setattr(executors, "select_all_active_user_timeouts", AsyncMock(return_value=[new_scope_timeout]))
    await load_user_timeout_cache(curr_time=t0)

    upsert_release.set()
    await upsert_task
    assert await get_user_timeout(server_id=111, user_id=222, curr_time=t0) is None
    loaded_444 = await get_user_timeout(server_id=111, user_id=444, curr_time=t0)
    assert loaded_444 is not None and loaded_444.user_id == 444

    # Ambiguous-commit failures from an old lifecycle state must not invalidate or clear a newer state's cache
    select_server_mock = AsyncMock()
    monkeypatch.setattr(executors, "select_server_timeouts", select_server_mock)
    for step in ("upsert", "delete", "prune"):
        current_lifecycle_state = (True, 1)
        err_started = asyncio.Event()
        err_release = asyncio.Event()

        async def _failing_op(
            *_args,
            _started: asyncio.Event = err_started,
            _release: asyncio.Event = err_release,
            _step: str = step,
            **_kwargs,
        ):
            _started.set()
            await _release.wait()
            raise mark_commit_ambiguous(RuntimeError(f"{_step} failed"))

        if step == "upsert":
            monkeypatch.setattr(executors, "upsert_user_timeout_row", _failing_op)
            op_task = asyncio.create_task(
                update_user_timeout(
                    server_id=111,
                    user_id=222,
                    moderator_id=333,
                    expires_at=t0 + timedelta(minutes=10),
                    curr_time=t0,
                )
            )
        elif step == "delete":
            monkeypatch.setattr(executors, "delete_user_timeout_row", _failing_op)
            op_task = asyncio.create_task(delete_user_timeout(server_id=111, user_id=444, curr_time=t0))
        else:
            monkeypatch.setattr(executors, "delete_expired_user_timeout_rows", _failing_op)
            op_task = asyncio.create_task(delete_expired_user_timeouts(curr_time=t0))

        await err_started.wait()
        current_lifecycle_state = (True, 2)
        err_release.set()
        with pytest.raises(RuntimeError, match=f"{step} failed"):
            await op_task

        assert timeout_cache.is_user_timeout_cache_loaded() is True
        loaded_444 = await get_user_timeout(server_id=111, user_id=444, curr_time=t0)
        assert loaded_444 is not None and loaded_444.user_id == 444
        select_server_mock.assert_not_awaited()


async def test_delete_expired_user_timeouts_invalidates_concurrently_mutated_servers(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    current_lifecycle_state = (True, 1)
    monkeypatch.setattr(client, "get_db_lifecycle_state", lambda: current_lifecycle_state)

    active_222 = UserTimeout(
        server_id=222,
        user_id=999,
        moderator_id=333,
        created_at=t0,
        expires_at=t0 + timedelta(minutes=30),
    )
    monkeypatch.setattr(executors, "select_all_active_user_timeouts", AsyncMock(return_value=[active_222]))
    await load_user_timeout_cache(curr_time=t0)

    # Case 1: update_user_timeout commits while delete_expired_user_timeouts is in flight -> server 111 invalidated
    sweep_started = asyncio.Event()
    sweep_release = asyncio.Event()

    async def _slow_prune(*, session, curr_time):
        del session, curr_time
        sweep_started.set()
        await sweep_release.wait()
        return 1

    updated_111 = UserTimeout(
        server_id=111,
        user_id=555,
        moderator_id=333,
        created_at=t0,
        expires_at=t0 + timedelta(minutes=20),
    )
    select_server_mock = AsyncMock(return_value=[])
    monkeypatch.setattr(executors, "delete_expired_user_timeout_rows", _slow_prune)
    monkeypatch.setattr(executors, "upsert_user_timeout_row", AsyncMock(return_value=updated_111))
    monkeypatch.setattr(executors, "select_server_timeouts", select_server_mock)

    sweep_task = asyncio.create_task(delete_expired_user_timeouts(curr_time=t0 + timedelta(minutes=5)))
    await sweep_started.wait()

    await update_user_timeout(
        server_id=111,
        user_id=555,
        moderator_id=333,
        expires_at=t0 + timedelta(minutes=20),
        curr_time=t0,
    )

    sweep_release.set()
    assert await sweep_task == 1

    # Untouched server 222 stays cached with zero DB reads, while server 111 reloads from DB
    loaded_222 = await get_user_timeout(server_id=222, user_id=999, curr_time=t0 + timedelta(minutes=5))
    assert loaded_222 is not None and loaded_222.user_id == 999
    select_server_mock.assert_not_awaited()

    assert await get_user_timeout(server_id=111, user_id=555, curr_time=t0 + timedelta(minutes=5)) is None
    select_server_mock.assert_awaited_once()

    # Case 2: update_user_timeout starts before sweep finishes and commits after sweep commits -> server 333 invalidated
    sweep_started.clear()
    sweep_release.clear()
    update_started = asyncio.Event()
    update_release = asyncio.Event()

    updated_333 = UserTimeout(
        server_id=333,
        user_id=777,
        moderator_id=333,
        created_at=t0,
        expires_at=t0 + timedelta(minutes=25),
    )

    async def _slow_upsert(*, session, server_id, user_id, moderator_id, expires_at, curr_time):
        del session, server_id, user_id, moderator_id, expires_at, curr_time
        update_started.set()
        await update_release.wait()
        return updated_333

    monkeypatch.setattr(executors, "upsert_user_timeout_row", _slow_upsert)
    select_server_mock.reset_mock()
    select_server_mock.return_value = [updated_333]

    sweep_task_2 = asyncio.create_task(delete_expired_user_timeouts(curr_time=t0 + timedelta(minutes=6)))
    await sweep_started.wait()

    update_task = asyncio.create_task(
        update_user_timeout(
            server_id=333,
            user_id=777,
            moderator_id=333,
            expires_at=t0 + timedelta(minutes=25),
            curr_time=t0,
        )
    )
    await update_started.wait()

    sweep_release.set()
    assert await sweep_task_2 == 1

    # Server 333 is dirty immediately after the sweep commits; even after update commits, next read reloads cleanly
    update_release.set()
    await update_task
    loaded_333 = await get_user_timeout(server_id=333, user_id=777, curr_time=t0 + timedelta(minutes=6))
    assert loaded_333 is not None and loaded_333.user_id == 777
    select_server_mock.assert_awaited_once()


async def test_handle_delete_expired_user_timeouts_clears_loaded_at_on_ambiguous_commit(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(executors, "select_all_active_user_timeouts", AsyncMock(return_value=[]))
    await load_user_timeout_cache(curr_time=t0)
    assert timeout_cache.is_user_timeout_cache_loaded() is True
    assert timeout_cache._loaded_at is not None

    # Ambiguous commit clears via tx.clear() first, then clear_user_timeout_cache(lifecycle_state=...)
    monkeypatch.setattr(
        executors,
        "delete_expired_user_timeout_rows",
        AsyncMock(side_effect=mark_commit_ambiguous(ConnectionResetError("prune ack dropped"))),
    )
    with pytest.raises(ConnectionResetError, match="prune ack dropped"):
        await handle_delete_expired_user_timeouts(curr_time=t0)

    assert timeout_cache.is_user_timeout_cache_loaded() is False
    assert timeout_cache._loaded_at is None


async def test_handle_delete_expired_user_timeouts_ambiguous_commit_aborts_inflight_load_all(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(executors, "select_all_active_user_timeouts", AsyncMock(return_value=[]))
    await load_user_timeout_cache(curr_time=t0)
    assert timeout_cache.is_user_timeout_cache_loaded() is True
    assert timeout_cache._loaded_at is not None

    load_started = asyncio.Event()
    load_release = asyncio.Event()

    async def _slow_select_all(*, session, curr_time):
        del session, curr_time
        load_started.set()
        await load_release.wait()
        return [
            UserTimeout(
                server_id=111,
                user_id=222,
                moderator_id=333,
                created_at=t0,
                expires_at=t0 + timedelta(minutes=30),
            )
        ]

    monkeypatch.setattr(executors, "select_all_active_user_timeouts", _slow_select_all)
    monkeypatch.setattr(
        executors,
        "delete_expired_user_timeout_rows",
        AsyncMock(side_effect=mark_commit_ambiguous(ConnectionResetError("prune ack dropped"))),
    )

    load_task = asyncio.create_task(load_user_timeout_cache(curr_time=t0 + timedelta(minutes=1)))
    await load_started.wait()

    with pytest.raises(ConnectionResetError, match="prune ack dropped"):
        await handle_delete_expired_user_timeouts(curr_time=t0 + timedelta(minutes=1))

    assert timeout_cache.is_user_timeout_cache_loaded() is False
    assert timeout_cache._loaded_at is None

    load_release.set()
    assert await load_task == 0
    assert timeout_cache.is_user_timeout_cache_loaded() is False
    assert timeout_cache._loaded_at is None
