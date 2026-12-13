import asyncio
from collections.abc import AsyncIterator, Hashable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field


@dataclass(slots=True)
class _LockEntry:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    refcount: int = 0


class KeyedAsyncLock[K: Hashable]:
    """Manages per-key asyncio locks with automatic refcounted cleanup when unused.

    Serializes concurrent tasks on the same key without blocking other keys, and
    deletes idle locks once no callers remain so memory does not grow forever.
    """

    def __init__(self) -> None:
        self._entries: dict[K, _LockEntry] = {}

    def __len__(self) -> int:
        return len(self._entries)

    def is_locked(self, key: K) -> bool:
        """Returns True if `key` currently has a held lock."""
        entry = self._entries.get(key)
        return entry is not None and entry.lock.locked()

    @asynccontextmanager
    async def acquire(self, key: K) -> AsyncIterator[None]:
        """Acquires the asyncio lock for `key` and removes it once no callers remain."""
        entry = self._entries.get(key)
        if entry is None:
            entry = _LockEntry()
            self._entries[key] = entry
        entry.refcount += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.refcount -= 1
            if entry.refcount == 0 and self._entries.get(key) is entry:
                del self._entries[key]
