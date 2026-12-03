import asyncio
from collections.abc import Hashable

import pytest

from utils.lock import KeyedAsyncLock


def test_initial_state_is_empty_and_unlocked() -> None:
    lock: KeyedAsyncLock[str] = KeyedAsyncLock()

    assert len(lock) == 0
    assert lock.is_locked("alpha") is False


async def test_acquire_tracks_lock_state_and_cleans_up_entry() -> None:
    lock: KeyedAsyncLock[str] = KeyedAsyncLock()

    async with lock.acquire("alpha"):
        assert len(lock) == 1
        assert lock.is_locked("alpha") is True

    assert lock.is_locked("alpha") is False
    assert len(lock) == 0


async def test_acquire_serializes_concurrent_callers_for_same_key() -> None:
    lock: KeyedAsyncLock[str] = KeyedAsyncLock()
    events: list[str] = []
    first_entered = asyncio.Event()
    release_first = asyncio.Event()

    async def first_worker() -> None:
        async with lock.acquire("shared"):
            events.append("first:enter")
            first_entered.set()
            await release_first.wait()
            events.append("first:exit")

    async def second_worker() -> None:
        await first_entered.wait()
        async with lock.acquire("shared"):
            events.append("second:enter")
            assert lock.is_locked("shared") is True
            events.append("second:exit")

    task1 = asyncio.create_task(first_worker())
    task2 = asyncio.create_task(second_worker())
    await first_entered.wait()
    await asyncio.sleep(0)

    assert len(lock) == 1
    assert lock.is_locked("shared") is True
    assert events == ["first:enter"]

    release_first.set()
    await asyncio.gather(task1, task2)

    assert events == ["first:enter", "first:exit", "second:enter", "second:exit"]
    assert lock.is_locked("shared") is False
    assert len(lock) == 0


async def test_acquire_allows_parallel_execution_for_distinct_keys() -> None:
    lock: KeyedAsyncLock[Hashable] = KeyedAsyncLock()
    both_entered = asyncio.Barrier(2)
    both_checked = asyncio.Barrier(2)

    async def worker(key: Hashable) -> None:
        async with lock.acquire(key):
            assert lock.is_locked(key) is True
            await both_entered.wait()
            assert len(lock) == 2
            await both_checked.wait()

    await asyncio.gather(worker(123), worker((123, "guild")))

    assert lock.is_locked(123) is False
    assert lock.is_locked((123, "guild")) is False
    assert len(lock) == 0


async def test_acquire_releases_and_cleans_up_on_exception() -> None:
    lock: KeyedAsyncLock[int] = KeyedAsyncLock()

    with pytest.raises(RuntimeError, match="boom"):
        async with lock.acquire(42):
            assert lock.is_locked(42) is True
            raise RuntimeError("boom")

    assert lock.is_locked(42) is False
    assert len(lock) == 0

    async with lock.acquire(42):
        assert lock.is_locked(42) is True
    assert len(lock) == 0


async def test_cancelled_waiter_does_not_leak_entry_or_block_key() -> None:
    lock: KeyedAsyncLock[str] = KeyedAsyncLock()
    holder_entered = asyncio.Event()
    release_holder = asyncio.Event()

    async def holder() -> None:
        async with lock.acquire("k"):
            holder_entered.set()
            await release_holder.wait()

    async def waiter() -> None:
        async with lock.acquire("k"):
            pass

    holder_task = asyncio.create_task(holder())
    await holder_entered.wait()

    waiter_task = asyncio.create_task(waiter())
    await asyncio.sleep(0)
    waiter_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await waiter_task

    assert lock.is_locked("k") is True
    release_holder.set()
    await holder_task

    assert lock.is_locked("k") is False
    assert len(lock) == 0

    async with lock.acquire("k"):
        assert lock.is_locked("k") is True
    assert len(lock) == 0
