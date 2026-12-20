import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import discord
import pytest

from utils.idempotency import (
    DEFAULT_IDEMPOTENCY_MAXSIZE,
    DEFAULT_IDEMPOTENCY_TTL,
    IdempotencyCache,
    IdempotencyGuard,
    build_message_idempotency_key,
    extract_message_idempotency_key,
)
from utils.lock import KeyedAsyncLock


def test_idempotency_cache_validates_params_and_enforces_ttl_lru_unmark_and_clear() -> None:
    bad_ttls: tuple[Any, ...] = (timedelta(0), timedelta(seconds=-5), 60, float("nan"), None)
    for bad_ttl in bad_ttls:
        with pytest.raises(ValueError, match="ttl"):
            IdempotencyCache(ttl=bad_ttl)

    bad_maxsizes: tuple[Any, ...] = (0, -1, True, 2.5, float("nan"), float("inf"), "10")
    for bad_maxsize in bad_maxsizes:
        with pytest.raises(ValueError, match="maxsize"):
            IdempotencyCache(maxsize=bad_maxsize)

    cache: IdempotencyCache[tuple[str, str]] = IdempotencyCache(ttl=DEFAULT_IDEMPOTENCY_TTL, maxsize=2)
    assert len(cache) == 0

    t0 = datetime(2026, 12, 4, 16, 0, 0, tzinfo=UTC)
    naive_t0 = datetime(2026, 12, 4, 16, 0, 0)
    cache.mark(("1", "10"), curr_time=naive_t0)
    cache.mark(("1", "11"), curr_time=t0 + timedelta(seconds=1))
    assert len(cache) == 2
    assert cache.contains(("1", "10"), curr_time=t0 + timedelta(minutes=19)) is True

    # Re-marking refreshes position in LRU order, so ("1", "11") is evicted before ("1", "10").
    cache.mark(("1", "10"), curr_time=t0 + timedelta(seconds=2))
    cache.mark(("1", "12"), curr_time=t0 + timedelta(seconds=3))
    assert len(cache) == 2
    assert cache.contains(("1", "11"), curr_time=t0 + timedelta(seconds=4)) is False
    assert cache.contains(("1", "10"), curr_time=t0 + timedelta(seconds=4)) is True
    assert cache.contains(("1", "12"), curr_time=t0 + timedelta(seconds=4)) is True

    # Expiry is evaluated at exact boundary (expires_at <= curr_time).
    assert cache.contains(("1", "10"), curr_time=t0 + timedelta(seconds=2) + DEFAULT_IDEMPOTENCY_TTL) is False
    assert cache.contains(("1", "12"), curr_time=t0 + timedelta(seconds=3) + DEFAULT_IDEMPOTENCY_TTL) is False
    assert len(cache) == 0

    cache.mark(("1", "20"), curr_time=t0)
    assert cache.unmark(("1", "20")) is True
    assert cache.unmark(("1", "20")) is False
    assert len(cache) == 0

    cache.mark(("1", "30"), curr_time=t0)
    cache.mark(("1", "31"), curr_time=t0)
    cache.clear()
    assert len(cache) == 0


def test_idempotency_cache_contains_refreshes_lru_order_without_extending_ttl() -> None:
    cache: IdempotencyCache[tuple[str, str]] = IdempotencyCache(ttl=DEFAULT_IDEMPOTENCY_TTL, maxsize=2)
    t0 = datetime(2026, 12, 4, 16, 0, 0, tzinfo=UTC)

    cache.mark(("1", "old"), curr_time=t0)
    cache.mark(("1", "mid"), curr_time=t0 + timedelta(seconds=1))

    # Accessing ("1", "old") via contains() moves it to MRU so ("1", "mid") is evicted instead.
    assert cache.contains(("1", "old"), curr_time=t0 + timedelta(minutes=5)) is True
    cache.mark(("1", "new"), curr_time=t0 + timedelta(minutes=6))

    assert cache.contains(("1", "mid"), curr_time=t0 + timedelta(minutes=7)) is False
    assert cache.contains(("1", "old"), curr_time=t0 + timedelta(minutes=7)) is True
    assert cache.contains(("1", "new"), curr_time=t0 + timedelta(minutes=7)) is True

    # Refreshing LRU order does not extend ("1", "old")'s original TTL deadline.
    assert cache.contains(("1", "old"), curr_time=t0 + DEFAULT_IDEMPOTENCY_TTL) is False


def test_build_and_extract_message_idempotency_key() -> None:
    assert build_message_idempotency_key(guild_id=111, message_id=900) == ("111", "900")
    assert build_message_idempotency_key(guild_id=" 111 ", message_id=" 900 ") == ("111", "900")
    assert build_message_idempotency_key(guild_id=None, message_id=900) == ("dm", "900")

    bad_msg_ids: tuple[Any, ...] = (None, True, False, 1.5, float("nan"), object(), "", "   ")
    for bad_msg_id in bad_msg_ids:
        with pytest.raises(ValueError, match="message_id"):
            build_message_idempotency_key(guild_id=111, message_id=bad_msg_id)

    bad_guild_ids: tuple[Any, ...] = (True, False, 1.5, float("nan"), object(), "", "   ")
    for bad_guild_id in bad_guild_ids:
        with pytest.raises(ValueError, match="guild_id"):
            build_message_idempotency_key(guild_id=bad_guild_id, message_id=900)

    guild_msg = MagicMock(spec=discord.Message)
    guild_msg.id = 9001
    guild_msg.guild = MagicMock(spec=discord.Guild, id=111)
    assert extract_message_idempotency_key(message=guild_msg) == ("111", "9001")

    # Explicit guild=None treats invocation as DM even if message.guild is mocked.
    assert extract_message_idempotency_key(message=guild_msg, guild=None) == ("dm", "9001")

    # Unset MagicMock guild.id falls back to "dm".
    mock_guild = MagicMock(spec=discord.Guild)
    assert extract_message_idempotency_key(message=guild_msg, guild=mock_guild) == ("dm", "9001")

    # Missing, blank, bool, or unset MagicMock message IDs return None safely.
    assert extract_message_idempotency_key(message=None) is None
    assert extract_message_idempotency_key(message=MagicMock(spec=discord.Message)) is None
    for invalid_id in (None, True, "   "):
        bad_msg = MagicMock(spec=discord.Message)
        bad_msg.id = invalid_id
        assert extract_message_idempotency_key(message=bad_msg) is None


async def test_idempotency_guard_methods_and_lock_serialization() -> None:
    guard: IdempotencyGuard[tuple[str, str]] = IdempotencyGuard()
    assert guard.cache.ttl == DEFAULT_IDEMPOTENCY_TTL
    assert guard.cache.maxsize == DEFAULT_IDEMPOTENCY_MAXSIZE
    assert isinstance(guard.locks, KeyedAsyncLock)
    assert len(guard) == 0

    t0 = datetime(2026, 12, 4, 17, 0, 0, tzinfo=UTC)
    key = ("111", "555")
    executions = 0
    first_entered = asyncio.Event()
    release_first = asyncio.Event()

    async def worker() -> bool:
        nonlocal executions
        async with guard.acquire(key):
            if guard.contains(key, curr_time=t0):
                return False
            first_entered.set()
            await release_first.wait()
            executions += 1
            guard.mark(key, curr_time=t0)
            return True

    task1 = asyncio.create_task(worker())
    await first_entered.wait()
    task2 = asyncio.create_task(worker())
    await asyncio.sleep(0)
    release_first.set()
    results = await asyncio.gather(task1, task2)

    assert sorted(results) == [False, True]
    assert executions == 1
    assert len(guard) == 1
    assert guard.contains(key, curr_time=t0 + timedelta(minutes=10)) is True
    assert guard.unmark(key) is True
    assert len(guard) == 0

    guard.mark(key, curr_time=t0)
    guard.clear()
    assert len(guard) == 0
