import asyncio
import time
from collections.abc import Awaitable, Callable, Hashable
from typing import Final

from cachetools import TTLCache

_MISSING: Final[object] = object()


class AsyncTTLCache[K: Hashable, V]:
    """Bounded async TTL cache with single-flight coalescing and synchronous `peek()`."""

    def __init__(
        self,
        *,
        maxsize: int,
        ttl: float,
        timer: Callable[[], float] = time.monotonic,
    ) -> None:
        if isinstance(maxsize, bool) or not isinstance(maxsize, int) or maxsize <= 0:
            raise ValueError("maxsize must be a positive integer")
        if isinstance(ttl, bool) or not isinstance(ttl, int | float) or ttl <= 0:
            raise ValueError("ttl must be positive")
        self._cache: TTLCache[K, V] = TTLCache(maxsize=maxsize, ttl=ttl, timer=timer)
        self._inflight: dict[K, asyncio.Task[V]] = {}

    def peek(self, key: K) -> tuple[bool, V | None]:
        """Synchronously returns `(found, value)` when `key` is cached and unexpired."""
        value = self._cache.get(key, _MISSING)
        if value is _MISSING:
            return False, None
        return True, value  # type: ignore[return-value]

    async def get_or_load(
        self,
        key: K,
        *,
        loader: Callable[[], Awaitable[V]],
        on_hit: Callable[[], None] | None = None,
        on_miss: Callable[[], None] | None = None,
    ) -> V:
        """Returns a cached value, joins an in-flight load, or runs `loader()` once."""
        found, cached = self.peek(key)
        if found:
            if on_hit is not None:
                on_hit()
            return cached  # type: ignore[return-value]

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

        task = loop.create_task(loader())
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

    def invalidate(self, key: K) -> bool:
        """Removes `key` from both the TTL cache and any in-flight tracking."""
        removed_cache = self._cache.pop(key, _MISSING) is not _MISSING
        removed_inflight = self._inflight.pop(key, None) is not None
        return removed_cache or removed_inflight

    def clear(self) -> None:
        """Clears all cached entries and detaches any tracked in-flight tasks."""
        self._cache.clear()
        self._inflight.clear()
