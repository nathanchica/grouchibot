import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from data import client
from data.timeout import cache as timeout_cache
from data.timeout import executors
from data.timeout.cache import (
    clear_timeouts_cache,
    invalidate_server_timeouts_cache,
    peek_cached_user_timeout,
    preload_server_timeouts_cache,
)
from data.timeout.models import UserTimeout
from data.timeout.mutations import delete_expired_user_timeouts, delete_user_timeout, update_user_timeout
from data.timeout.queries import get_user_timeout, get_user_timeouts


@pytest.fixture(autouse=True)
def _clean_timeout_cache(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    clear_timeouts_cache()

    @asynccontextmanager
    async def _fake_session_ctx() -> AsyncIterator[MagicMock]:
        yield MagicMock()

    monkeypatch.setattr(client, "get_session", _fake_session_ctx)
    monkeypatch.setattr(client, "get_transaction", _fake_session_ctx)
    yield
    clear_timeouts_cache()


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

    first = await get_user_timeout(server_id="111", user_id="222", curr_time=t0)
    second = await get_user_timeout(server_id=111, user_id=222, curr_time=t0 + timedelta(seconds=30))
    assert first is not None and first.expires_at == active.expires_at
    assert second is not None and second is not first
    assert select_server_mock.await_count == 1
    assert select_server_mock.await_args.kwargs["curr_time"] == t0
    assert select_one_mock.await_count == 0

    # Once curr_time passes expiration, cache hit still returns None without hitting DB again
    later = t0 + timedelta(minutes=10)
    assert await get_user_timeout(server_id=111, user_id=222, curr_time=later) is None
    assert select_server_mock.await_count == 1

    # include_expired bypasses cache and reads expired row
    expired = await get_user_timeout(server_id=111, user_id=222, curr_time=later, include_expired=True)
    assert expired is active
    assert select_one_mock.await_count == 1
    assert select_one_mock.await_args.kwargs["curr_time"] == later
    assert select_one_mock.await_args.kwargs["include_expired"] is True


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
    assert only_active == [active]
    assert select_server_mock.await_args.kwargs["curr_time"] == t0
    assert select_server_mock.await_args.kwargs["include_expired"] is False

    all_rows = await get_user_timeouts(server_id=111, curr_time=t0, include_expired=True)
    assert all_rows == [expired, active]
    assert select_server_mock.await_args.kwargs["curr_time"] == t0
    assert select_server_mock.await_args.kwargs["include_expired"] is True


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
            moderator_id="222",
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
        server_id="111",
        user_id="222",
        moderator_id="333",
        expires_at=t0 + timedelta(minutes=15),
        curr_time=t0,
    )
    assert res is saved
    upsert_mock.assert_awaited_once()
    assert upsert_mock.await_args.kwargs["expires_at"] == t0 + timedelta(minutes=15)
    assert upsert_mock.await_args.kwargs["curr_time"] == t0

    # Write-through updates cached map in place without re-reading DB
    select_server_mock.return_value = [saved]
    loaded = await get_user_timeout(server_id=111, user_id=222, curr_time=t0)
    assert loaded is not None and loaded.user_id == 222
    assert select_server_mock.await_count == 1

    removed = await delete_user_timeout(server_id=111, user_id=222, curr_time=t0)
    assert removed is saved
    assert delete_mock.await_args.kwargs["curr_time"] == t0
    assert delete_mock.await_args.kwargs["include_expired"] is False

    # Write-through delete removes user from cached map without re-reading DB
    select_server_mock.return_value = []
    assert await get_user_timeout(server_id=111, user_id=222, curr_time=t0) is None
    assert select_server_mock.await_count == 1

    # Prune keeps cached servers warm while removing expired rows
    assert await delete_expired_user_timeouts(curr_time=t0) == 3
    prune_mock.assert_awaited_once()
    assert prune_mock.await_args.kwargs["curr_time"] == t0
    await get_user_timeout(server_id=111, user_id=222, curr_time=t0)
    assert select_server_mock.await_count == 1

    # Writing to an uncached server does NOT fabricate a partial cached map
    clear_timeouts_cache()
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

    # Failure during update invalidates cache
    monkeypatch.setattr(executors, "upsert_user_timeout_row", AsyncMock(side_effect=RuntimeError("tx boom")))
    with pytest.raises(RuntimeError, match="tx boom"):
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
    assert timeout_cache.TIMEOUT_CACHE_TTL_SECONDS == 90_000
    assert timeout_cache._cache.ttl == timeout_cache.TIMEOUT_CACHE_TTL_SECONDS


async def test_timeout_cache_invalidation_and_inflight_race(monkeypatch: pytest.MonkeyPatch):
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

    assert invalidate_server_timeouts_cache(server_id=111) is False

    inflight_task = asyncio.create_task(timeout_cache.get_cached_user_timeout(server_id=111, user_id=222, curr_time=t0))
    await started.wait()

    # Invalidating while load is in-flight prevents stale load from populating cache
    assert invalidate_server_timeouts_cache(server_id=111) is True
    assert invalidate_server_timeouts_cache(server_id=111) is False
    release.set()

    loaded_during_race = await inflight_task
    assert loaded_during_race is not None and loaded_during_race.user_id == 222

    # Next read must hit DB again and return fresh state rather than stale cached data
    loaded_after = await timeout_cache.get_cached_user_timeout(server_id=111, user_id=444, curr_time=t0)
    assert loaded_after is not None and loaded_after.user_id == 444
    assert calls == 2

    # Normal cached entry invalidates True then False
    assert invalidate_server_timeouts_cache(server_id=111) is True
    assert invalidate_server_timeouts_cache(server_id=111) is False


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
    assert select_server_mock.await_args.kwargs["curr_time"] == expected_utc

    assert await get_user_timeout(server_id=111, user_id=222, curr_time=pst, use_cache=False) is saved
    assert select_one_mock.await_args.kwargs["curr_time"] == expected_utc

    assert await get_user_timeouts(server_id=111, curr_time=naive) == [saved]
    assert select_server_mock.await_args.kwargs["curr_time"] == expected_utc

    await update_user_timeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        expires_at=expires_naive,
        curr_time=pst,
    )
    assert upsert_mock.await_args.kwargs["curr_time"] == expected_utc
    assert upsert_mock.await_args.kwargs["expires_at"] == expected_utc + timedelta(minutes=10)

    await delete_user_timeout(server_id=111, user_id=222, curr_time=pst)
    assert delete_mock.await_args.kwargs["curr_time"] == expected_utc

    assert await delete_expired_user_timeouts(curr_time=naive) == 2
    assert prune_mock.await_args.kwargs["curr_time"] == expected_utc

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

    # Cache was still populated by the shared load task
    cached_hit = await timeout_cache.get_cached_user_timeout(server_id=111, user_id=222, curr_time=t0)
    assert cached_hit is not None and cached_hit.user_id == 222
    assert calls == 1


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


async def test_peek_and_preload_server_timeouts_cache(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    assert peek_cached_user_timeout(server_id=111, user_id=222, curr_time=t0) == (False, None)

    select_many_mock = AsyncMock()
    monkeypatch.setattr(executors, "select_servers_timeouts", select_many_mock)
    assert await preload_server_timeouts_cache(server_ids=[], curr_time=t0) == 0
    select_many_mock.assert_not_awaited()

    active_111 = UserTimeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        created_at=t0,
        expires_at=t0 + timedelta(minutes=10),
    )
    select_many_mock.return_value = [active_111]
    select_one_mock = AsyncMock()
    monkeypatch.setattr(executors, "select_server_timeouts", select_one_mock)

    populated = await preload_server_timeouts_cache(server_ids=[111, 444, 111], curr_time=t0)
    assert populated == 2
    select_many_mock.assert_awaited_once()

    found_active, peeked_active = peek_cached_user_timeout(server_id=111, user_id=222, curr_time=t0)
    assert found_active is True and peeked_active is not None and peeked_active.expires_at == active_111.expires_at
    assert peek_cached_user_timeout(server_id=444, user_id=222, curr_time=t0) == (True, None)
    assert peek_cached_user_timeout(server_id=111, user_id=222, curr_time=t0 + timedelta(minutes=10)) == (True, None)
    # Earlier curr_time than fetched_curr_time reports cache miss for safety
    assert peek_cached_user_timeout(server_id=111, user_id=222, curr_time=t0 - timedelta(seconds=1)) == (False, None)
    select_one_mock.assert_not_awaited()

    # Concurrent mutation while preload read is in-flight skips overwriting mutated guild
    clear_timeouts_cache()
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_select_many(*, session, server_ids, curr_time, include_expired):
        del session, server_ids, curr_time, include_expired
        started.set()
        await release.wait()
        return [active_111]

    monkeypatch.setattr(executors, "select_servers_timeouts", _slow_select_many)
    preload_task = asyncio.create_task(preload_server_timeouts_cache(server_ids=[111, 444], curr_time=t0))
    await started.wait()

    invalidate_server_timeouts_cache(server_id=111)
    release.set()

    assert await preload_task == 1
    assert peek_cached_user_timeout(server_id=111, user_id=222, curr_time=t0) == (False, None)
    assert peek_cached_user_timeout(server_id=444, user_id=222, curr_time=t0) == (True, None)


async def test_prune_cached_expired_user_timeouts_blocks_stale_preload_and_inflight_load(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    expired_soon = UserTimeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        created_at=t0,
        expires_at=t0 + timedelta(minutes=5),
    )
    still_active = UserTimeout(
        server_id=111,
        user_id=444,
        moderator_id=333,
        created_at=t0,
        expires_at=t0 + timedelta(minutes=20),
    )

    # 1. Preload race: pruning during an in-flight preload advances `_mutation_versions` and skips stale overwrite
    monkeypatch.setattr(executors, "select_server_timeouts", AsyncMock(return_value=[expired_soon, still_active]))
    await timeout_cache.get_cached_server_timeouts(server_id=111, curr_time=t0)

    preload_started = asyncio.Event()
    preload_release = asyncio.Event()

    async def _slow_preload_select(*, session, server_ids, curr_time, include_expired):
        del session, server_ids, curr_time, include_expired
        preload_started.set()
        await preload_release.wait()
        return [expired_soon]

    monkeypatch.setattr(executors, "select_servers_timeouts", _slow_preload_select)
    preload_task = asyncio.create_task(preload_server_timeouts_cache(server_ids=[111, 444], curr_time=t0))
    await preload_started.wait()

    assert timeout_cache.prune_cached_expired_user_timeouts(curr_time=t0 + timedelta(minutes=5)) == 1
    preload_release.set()

    assert await preload_task == 1
    assert peek_cached_user_timeout(server_id=111, user_id=222, curr_time=t0) == (True, None)
    found_active, peeked_active = peek_cached_user_timeout(server_id=111, user_id=444, curr_time=t0)
    assert found_active is True and peeked_active is not None and peeked_active.user_id == 444
    assert peek_cached_user_timeout(server_id=444, user_id=222, curr_time=t0) == (True, None)

    # 2. In-flight read race: pruning detaches `_inflight[key]` so an older read finishing later cannot repopulate
    clear_timeouts_cache()
    t1 = t0 + timedelta(minutes=1)
    read_started = asyncio.Event()
    read_release = asyncio.Event()

    async def _slow_earlier_select(*, session, server_id, curr_time, include_expired):
        del session, server_id, include_expired
        if curr_time == t1:
            return [expired_soon]
        read_started.set()
        await read_release.wait()
        return [expired_soon]

    monkeypatch.setattr(executors, "select_server_timeouts", _slow_earlier_select)
    await timeout_cache.get_cached_user_timeout(server_id=111, user_id=222, curr_time=t1)

    inflight_read = asyncio.create_task(timeout_cache.get_cached_user_timeout(server_id=111, user_id=222, curr_time=t0))
    await read_started.wait()

    assert timeout_cache.prune_cached_expired_user_timeouts(curr_time=t1 + timedelta(minutes=4)) == 1
    read_release.set()

    await inflight_read
    assert peek_cached_user_timeout(server_id=111, user_id=222, curr_time=t1) == (True, None)


async def test_timeout_mutations_guard_cache_updates_and_invalidation_across_scope_changes(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    current_scope = (True, 1)
    monkeypatch.setattr(client, "get_client_cache_scope", lambda: current_scope)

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

    # 1. Succeeding update/delete/prune started in old scope must not mutate new scope's cache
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

    current_scope = (True, 2)
    monkeypatch.setattr(executors, "select_server_timeouts", AsyncMock(return_value=[new_scope_timeout]))
    assert await timeout_cache.get_cached_user_timeout(server_id=111, user_id=444, curr_time=t0) is not None

    upsert_release.set()
    await upsert_task
    assert peek_cached_user_timeout(server_id=111, user_id=222, curr_time=t0) == (True, None)
    found_new, peeked_new = peek_cached_user_timeout(server_id=111, user_id=444, curr_time=t0)
    assert found_new is True and peeked_new is not None and peeked_new.user_id == 444

    # Delete and prune started in old scope must also leave new scope's cache untouched
    current_scope = (True, 1)
    delete_started = asyncio.Event()
    delete_release = asyncio.Event()

    async def _slow_delete(*, session, server_id, user_id, curr_time, include_expired):
        del session, server_id, user_id, curr_time, include_expired
        delete_started.set()
        await delete_release.wait()
        return old_timeout

    monkeypatch.setattr(executors, "delete_user_timeout_row", _slow_delete)
    delete_task = asyncio.create_task(delete_user_timeout(server_id=111, user_id=444, curr_time=t0))
    await delete_started.wait()

    current_scope = (True, 2)
    delete_release.set()
    await delete_task
    found_new, peeked_new = peek_cached_user_timeout(server_id=111, user_id=444, curr_time=t0)
    assert found_new is True and peeked_new is not None and peeked_new.user_id == 444

    current_scope = (True, 1)
    prune_started = asyncio.Event()
    prune_release = asyncio.Event()

    async def _slow_prune(*, session, curr_time):
        del session, curr_time
        prune_started.set()
        await prune_release.wait()
        return 1

    monkeypatch.setattr(executors, "delete_expired_user_timeout_rows", _slow_prune)
    prune_task = asyncio.create_task(delete_expired_user_timeouts(curr_time=t0 + timedelta(minutes=25)))
    await prune_started.wait()

    current_scope = (True, 2)
    prune_release.set()
    assert await prune_task == 1
    found_new, peeked_new = peek_cached_user_timeout(server_id=111, user_id=444, curr_time=t0)
    assert found_new is True and peeked_new is not None and peeked_new.user_id == 444

    # 2. Failing upsert/delete/prune started in old scope must not invalidate or clear new scope's cache
    for step in ("upsert", "delete", "prune"):
        current_scope = (True, 1)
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
            raise RuntimeError(f"{_step} failed")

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
        current_scope = (True, 2)
        err_release.set()
        with pytest.raises(RuntimeError, match=f"{step} failed"):
            await op_task

        found_new, peeked_new = peek_cached_user_timeout(server_id=111, user_id=444, curr_time=t0)
        assert found_new is True and peeked_new is not None and peeked_new.user_id == 444

    # 3. Same-scope cache clear (`clear_timeouts_cache`) bumps generation and blocks stale upsert write-through
    scope_token, gen_before = timeout_cache.get_timeout_cache_token()
    clear_timeouts_cache()
    assert await timeout_cache.get_cached_user_timeout(server_id=111, user_id=444, curr_time=t0) is not None
    assert (
        timeout_cache.apply_cached_user_timeout_upsert(
            timeout=old_timeout,
            scope=scope_token,
            cache_generation=gen_before,
        )
        is False
    )
    assert peek_cached_user_timeout(server_id=111, user_id=222, curr_time=t0) == (True, None)
