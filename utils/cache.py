import asyncio
import math
import time
from collections.abc import Awaitable, Callable, Hashable, Mapping, Sequence
from enum import Enum
from typing import Final, Literal

from cachetools import TTLCache

from utils.validation import is_strict_int, is_strict_number


class _Missing(Enum):
    TOKEN = "missing"


# Single-member enum sentinel lets Pyright narrow cache hits to V without type: ignore.
_MISSING: Final[_Missing] = _Missing.TOKEN


async def _await_value[T](awaitable: Awaitable[T]) -> T:
    """Wraps an arbitrary `Awaitable` in a coroutine so `loop.create_task` accepts it both at runtime and in Pyright."""
    return await awaitable


class AsyncTTLCache[K: Hashable, V]:
    """Bounded async TTL cache with single-flight coalescing and synchronous `peek()`."""

    def __init__(
        self,
        *,
        maxsize: int,
        ttl: float,
        timer: Callable[[], float] = time.monotonic,
    ) -> None:
        if not is_strict_int(maxsize) or maxsize <= 0:
            raise ValueError("maxsize must be a positive integer")
        if not is_strict_number(ttl) or not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("ttl must be positive")
        self._cache: TTLCache[K, V] = TTLCache(maxsize=maxsize, ttl=ttl, timer=timer)
        self._inflight: dict[K, asyncio.Future[V]] = {}
        self._generation: int = 0

    def _get_cached(self, key: K) -> V | _Missing:
        return self._cache.get(key, _MISSING)

    @property
    def generation(self) -> int:
        """Monotonic counter incremented whenever `clear()` is called."""
        return self._generation

    def peek(self, key: K) -> tuple[Literal[True], V] | tuple[Literal[False], None]:
        """Synchronously returns `(found, value)` when `key` is cached and unexpired."""
        value = self._get_cached(key)
        if isinstance(value, _Missing):
            return False, None
        return True, value

    async def get_or_load(
        self,
        key: K,
        *,
        loader: Callable[[], Awaitable[V]],
        on_hit: Callable[[], None] | None = None,
        on_miss: Callable[[], None] | None = None,
    ) -> V:
        """Returns a cached value, joins an in-flight load, or runs `loader()` once."""
        cached = self._get_cached(key)
        if not isinstance(cached, _Missing):
            if on_hit is not None:
                on_hit()
            return cached

        loop = asyncio.get_running_loop()
        existing = self._inflight.get(key)
        if existing is not None:
            if existing.get_loop() is loop:
                if on_hit is not None:
                    on_hit()
                return await asyncio.shield(existing)
            self._inflight.pop(key, None)

        if on_miss is not None:
            on_miss()

        task = loop.create_task(_await_value(loader()))
        self._inflight[key] = task

        def _on_done(done_task: asyncio.Task[V]) -> None:
            try:
                if done_task.cancelled():
                    return
                if done_task.exception() is not None:
                    return
                if self._inflight.get(key) is done_task:
                    self._cache[key] = done_task.result()
            finally:
                if self._inflight.get(key) is done_task:
                    self._inflight.pop(key, None)

        task.add_done_callback(_on_done)
        return await asyncio.shield(task)

    async def get_many_or_load(
        self,
        keys: Sequence[K],
        *,
        loader: Callable[[list[K]], Awaitable[Mapping[K, V]]],
        missing_value: V,
        on_hit: Callable[[], None] | None = None,
        on_miss: Callable[[], None] | None = None,
    ) -> dict[K, V]:
        """Returns cached values, joins any in-flight loads, and batch-loads remaining missed keys."""
        unique_keys = list(dict.fromkeys(keys))
        if not unique_keys:
            return {}

        loop = asyncio.get_running_loop()
        results: dict[K, V] = {}
        inflight_waits: dict[K, asyncio.Future[V]] = {}
        missed_keys: list[K] = []

        for key in unique_keys:
            cached = self._get_cached(key)
            if not isinstance(cached, _Missing):
                if on_hit is not None:
                    on_hit()
                results[key] = cached
                continue

            existing = self._inflight.get(key)
            if existing is not None:
                if existing.get_loop() is loop:
                    if on_hit is not None:
                        on_hit()
                    inflight_waits[key] = existing
                    continue
                self._inflight.pop(key, None)

            if on_miss is not None:
                on_miss()
            missed_keys.append(key)

        if missed_keys:
            pending_futures: dict[K, asyncio.Future[V]] = {key: loop.create_future() for key in missed_keys}
            for key, fut in pending_futures.items():
                self._inflight[key] = fut

            try:
                batch_task = loop.create_task(_await_value(loader(list(missed_keys))))
            except Exception:
                for key, fut in pending_futures.items():
                    if self._inflight.get(key) is fut:
                        self._inflight.pop(key, None)
                    if not fut.done():
                        fut.cancel()
                raise

            def _on_batch_done(done_task: asyncio.Task[Mapping[K, V]]) -> None:
                try:
                    if done_task.cancelled():
                        for fut in pending_futures.values():
                            if not fut.done():
                                fut.cancel()
                        return

                    exc = done_task.exception()
                    if exc is not None:
                        for fut in pending_futures.values():
                            if not fut.done():
                                fut.set_exception(exc)
                                fut.exception()
                        return

                    loaded = done_task.result()
                    for key, fut in pending_futures.items():
                        val = loaded.get(key, missing_value)
                        if self._inflight.get(key) is fut:
                            self._cache[key] = val
                        if not fut.done():
                            fut.set_result(val)
                finally:
                    for key, fut in pending_futures.items():
                        if self._inflight.get(key) is fut:
                            self._inflight.pop(key, None)

            batch_task.add_done_callback(_on_batch_done)
            inflight_waits.update(pending_futures)

        if inflight_waits:
            wait_keys = [key for key in unique_keys if key in inflight_waits]
            wait_values = await asyncio.gather(*(asyncio.shield(inflight_waits[key]) for key in wait_keys))
            for key, val in zip(wait_keys, wait_values, strict=True):
                results[key] = val

        return results

    def set(self, key: K, value: V, *, expected_generation: int | None = None) -> bool:
        """Stores `value` in the TTL cache and detaches any superseded in-flight load for `key`."""
        if expected_generation is not None and expected_generation != self._generation:
            return False
        self._inflight.pop(key, None)
        self._cache[key] = value
        return True

    def invalidate(self, key: K) -> bool:
        """Removes `key` from both the TTL cache and any in-flight tracking."""
        removed_cache = self._cache.pop(key, _MISSING) is not _MISSING
        removed_inflight = self._inflight.pop(key, None) is not None
        return removed_cache or removed_inflight

    def clear(self) -> None:
        """Clears all cached entries, advances `generation`, and detaches any tracked in-flight tasks."""
        self._generation += 1
        self._cache.clear()
        self._inflight.clear()
