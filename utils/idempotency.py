from collections import OrderedDict
from collections.abc import Hashable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime, timedelta
from typing import Final, TypeGuard

from utils.lock import KeyedAsyncLock
from utils.types import UNSET, UnsetType
from utils.validation import is_strict_int, is_strict_int_or_str

DEFAULT_IDEMPOTENCY_TTL: Final[timedelta] = timedelta(minutes=20)
DEFAULT_IDEMPOTENCY_MAXSIZE: Final[int] = 4096


def _is_timedelta(value: object) -> TypeGuard[timedelta]:
    return isinstance(value, timedelta)


def _resolve_utc_now(*, curr_time: datetime | None = None) -> datetime:
    if curr_time is None:
        return datetime.now(UTC)
    return curr_time.replace(tzinfo=UTC) if curr_time.tzinfo is None else curr_time.astimezone(UTC)


def build_message_idempotency_key(*, guild_id: int | str | None, message_id: int | str) -> tuple[str, str]:
    """Returns a normalized `(scope, message_id)` key for message-scoped idempotency."""
    if not is_strict_int_or_str(message_id):
        raise ValueError("message_id must be an int or non-empty string")
    normalized_message_id = str(message_id).strip()
    if not normalized_message_id:
        raise ValueError("message_id must not be empty")

    if guild_id is None:
        scope = "dm"
    elif not is_strict_int_or_str(guild_id):
        raise ValueError("guild_id must be an int, non-empty string, or None")
    else:
        scope = str(guild_id).strip()
        if not scope:
            raise ValueError("guild_id must not be empty")
    return (scope, normalized_message_id)


def extract_message_idempotency_key(
    *,
    message: object | None,
    guild: object = UNSET,
) -> tuple[str, str] | None:
    """Extracts `(scope, message_id)` from a message/guild pair, returning None if message ID is invalid."""
    raw_message_id = getattr(message, "id", None)
    if not is_strict_int_or_str(raw_message_id):
        return None
    normalized_message_id = str(raw_message_id).strip()
    if not normalized_message_id:
        return None

    resolved_guild = getattr(message, "guild", None) if isinstance(guild, UnsetType) else guild
    raw_guild_id = getattr(resolved_guild, "id", None) if resolved_guild is not None else None
    if not is_strict_int_or_str(raw_guild_id):
        guild_id: str | None = None
    else:
        guild_id = str(raw_guild_id).strip() or None
    return build_message_idempotency_key(guild_id=guild_id, message_id=normalized_message_id)


class IdempotencyCache[K: Hashable]:
    """Bounded in-memory TTL/LRU cache tracking recently executed keys."""

    def __init__(
        self,
        *,
        ttl: timedelta = DEFAULT_IDEMPOTENCY_TTL,
        maxsize: int = DEFAULT_IDEMPOTENCY_MAXSIZE,
    ) -> None:
        if not _is_timedelta(ttl) or ttl <= timedelta(0):
            raise ValueError("ttl must be positive")
        if not is_strict_int(maxsize) or maxsize <= 0:
            raise ValueError("maxsize must be a positive integer")
        self.ttl = ttl
        self.maxsize = maxsize
        self._entries: OrderedDict[K, datetime] = OrderedDict()

    def __len__(self) -> int:
        return len(self._entries)

    def _prune_expired(self, *, current_now: datetime) -> None:
        expired_keys = [key for key, expires_at in self._entries.items() if expires_at <= current_now]
        for key in expired_keys:
            del self._entries[key]

    def contains(self, key: K, *, curr_time: datetime | None = None) -> bool:
        """Returns True when `key` was recorded within the active TTL window, refreshing its LRU position."""
        current_now = _resolve_utc_now(curr_time=curr_time)
        self._prune_expired(current_now=current_now)
        if key not in self._entries:
            return False
        self._entries.move_to_end(key)
        return True

    def mark(self, key: K, *, curr_time: datetime | None = None) -> None:
        """Records `key` as executed until `curr_time + ttl`, evicting the oldest entry if full."""
        current_now = _resolve_utc_now(curr_time=curr_time)
        self._prune_expired(current_now=current_now)
        if key in self._entries:
            self._entries.move_to_end(key)
        self._entries[key] = current_now + self.ttl
        while len(self._entries) > self.maxsize:
            self._entries.popitem(last=False)

    def unmark(self, key: K) -> bool:
        """Removes `key` from the cache if present, returning True when removed."""
        return self._entries.pop(key, None) is not None

    def clear(self) -> None:
        """Clears all cached idempotency keys."""
        self._entries.clear()


class IdempotencyGuard[K: Hashable]:
    """Pairs a keyed async lock with a bounded TTL idempotency cache."""

    def __init__(
        self,
        *,
        cache: IdempotencyCache[K] | None = None,
        locks: KeyedAsyncLock[K] | None = None,
    ) -> None:
        self.cache: IdempotencyCache[K] = IdempotencyCache() if cache is None else cache
        self.locks: KeyedAsyncLock[K] = KeyedAsyncLock() if locks is None else locks

    def __len__(self) -> int:
        return len(self.cache)

    def contains(self, key: K, *, curr_time: datetime | None = None) -> bool:
        """Returns True when `key` is currently cached as executed."""
        return self.cache.contains(key, curr_time=curr_time)

    def mark(self, key: K, *, curr_time: datetime | None = None) -> None:
        """Records `key` in the TTL idempotency cache."""
        self.cache.mark(key, curr_time=curr_time)

    def unmark(self, key: K) -> bool:
        """Removes `key` from the cache if present."""
        return self.cache.unmark(key)

    def clear(self) -> None:
        """Clears all cached idempotency keys."""
        self.cache.clear()

    def acquire(self, key: K) -> AbstractAsyncContextManager[None]:
        """Returns an async context manager serializing concurrent work on `key`."""
        return self.locks.acquire(key)
