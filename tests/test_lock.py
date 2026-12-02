import asyncio

import pytest

from utils import KeyedAsyncLock
from utils.lock import KeyedAsyncLock as DirectKeyedAsyncLock


def test_keyed_async_lock_reexported_from_utils():
    assert KeyedAsyncLock is DirectKeyedAsyncLock


async def test_keyed_async_lock_serializes_same_key_and_cleans_up():
    locks: KeyedAsyncLock[tuple[str, str]] = KeyedAsyncLock()
    key = ("guild_1", "msg_1")
    events: list[str] = []
    first_entered = asyncio.Event()
    release_first = asyncio.Event()

    async def first() -> None:
        async with locks.acquire(key):
            events.append("first_enter")
            assert locks.is_locked(key) is True
            assert len(locks) == 1
            first_entered.set()
            await release_first.wait()
            events.append("first_exit")

    async def second() -> None:
        await first_entered.wait()
        async with locks.acquire(key):
            events.append("second_enter")
            assert locks.is_locked(key) is True
            events.append("second_exit")

    task1 = asyncio.create_task(first())
    task2 = asyncio.create_task(second())
    await first_entered.wait()
    await asyncio.sleep(0)
    assert events == ["first_enter"]

    release_first.set()
    await asyncio.gather(task1, task2)

    assert events == ["first_enter", "first_exit", "second_enter", "second_exit"]
    assert locks.is_locked(key) is False
    assert len(locks) == 0


async def test_keyed_async_lock_allows_distinct_keys_in_parallel():
    locks: KeyedAsyncLock[str] = KeyedAsyncLock()
    key_a_entered = asyncio.Event()
    key_b_finished = asyncio.Event()

    async def hold_a() -> None:
        async with locks.acquire("key_a"):
            key_a_entered.set()
            await key_b_finished.wait()

    async def run_b() -> None:
        await key_a_entered.wait()
        async with locks.acquire("key_b"):
            assert len(locks) == 2
            assert locks.is_locked("key_a") is True
            assert locks.is_locked("key_b") is True
            key_b_finished.set()

    await asyncio.gather(hold_a(), run_b())
    assert len(locks) == 0


async def test_keyed_async_lock_cleans_up_on_exception_and_cancellation():
    locks: KeyedAsyncLock[str] = KeyedAsyncLock()

    with pytest.raises(RuntimeError, match="boom"):
        async with locks.acquire("err_key"):
            assert locks.is_locked("err_key") is True
            raise RuntimeError("boom")

    assert locks.is_locked("err_key") is False
    assert len(locks) == 0

    holder_entered = asyncio.Event()
    waiter_started = asyncio.Event()
    release_holder = asyncio.Event()

    async def holder() -> None:
        async with locks.acquire("cancel_key"):
            holder_entered.set()
            await release_holder.wait()

    async def cancelled_waiter() -> None:
        await holder_entered.wait()
        waiter_started.set()
        async with locks.acquire("cancel_key"):
            pass

    holder_task = asyncio.create_task(holder())
    waiter_task = asyncio.create_task(cancelled_waiter())
    await waiter_started.wait()
    await asyncio.sleep(0)

    waiter_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter_task

    assert locks.is_locked("cancel_key") is True
    assert len(locks) == 1

    release_holder.set()
    await holder_task
    assert locks.is_locked("cancel_key") is False
    assert len(locks) == 0
