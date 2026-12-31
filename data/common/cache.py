from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Hashable, Mapping
from contextlib import asynccontextmanager
from enum import Enum
from typing import Final, Literal

from data import client
from data.client import ClientCacheScope
from utils.lock import KeyedAsyncLock


class _Missing(Enum):
    TOKEN = "missing"


# Single-member enum sentinel lets Pyright narrow cache hits to V without type: ignore.
_MISSING: Final[_Missing] = _Missing.TOKEN


class ScopedKeyMutation[K: Hashable, V]:
    """Mutation handle bound to one key and scope inside `AuthoritativeCache.mutation_scope`."""

    __slots__ = ("_cache", "_closed", "_global_invalidation_epoch", "_key", "_scope")

    def __init__(
        self,
        *,
        cache: AuthoritativeCache[K, V],
        key: K,
        scope: ClientCacheScope,
        global_invalidation_epoch: int,
    ) -> None:
        self._cache = cache
        self._closed = False
        self._global_invalidation_epoch = global_invalidation_epoch
        self._key = key
        self._scope = scope

    def _close(self) -> None:
        self._closed = True

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("ScopedKeyMutation cannot be used after its mutation_scope exits")

    def _invalidate_if_globally_superseded(self) -> bool:
        # A concurrent global invalidation, clear, or transform may have superseded the state
        # this key mutation observed, so keep the key dirty/evicted instead of writing stale data.
        if self._cache._global_invalidation_epoch != self._global_invalidation_epoch:
            self._cache.invalidate(self._key, scope=self._scope)
            return True
        return False

    @property
    def key(self) -> K:
        """Returns the cache key locked for this mutation scope."""
        return self._key

    @property
    def scope(self) -> ClientCacheScope:
        """Returns the client cache scope captured when the mutation lock was acquired."""
        return self._scope

    def set(self, value: V) -> bool:
        """Stores `value` for the locked key when scope matches and no global invalidation occurred."""
        self._ensure_open()
        if self._invalidate_if_globally_superseded():
            return False
        return self._cache.set(self._key, value=value, scope=self._scope)

    def delete(self) -> bool:
        """Removes the locked key's persisted entry when scope matches and no global invalidation occurred."""
        self._ensure_open()
        if self._invalidate_if_globally_superseded():
            return False
        return self._cache.delete(self._key, scope=self._scope)

    def update_if_cached(self, *, updater: Callable[[V], V | None]) -> bool:
        """Applies a partial update for the locked key when clean or cached and no global invalidation occurred."""
        self._ensure_open()
        if self._invalidate_if_globally_superseded():
            return False
        return self._cache.update_if_cached(self._key, updater=updater, scope=self._scope)

    def invalidate(self) -> bool:
        """Marks the locked key dirty (or evicts its fallback entry) when the captured scope matches."""
        self._ensure_open()
        return self._cache.invalidate(self._key, scope=self._scope)


class ScopedGlobalMutation[K: Hashable, V]:
    """Mutation handle bound to a scope inside `AuthoritativeCache.global_mutation_scope`."""

    __slots__ = ("_cache", "_closed", "_invalidate_concurrent", "_scope")

    def __init__(
        self,
        *,
        cache: AuthoritativeCache[K, V],
        scope: ClientCacheScope,
        invalidate_concurrent: Callable[[], int],
    ) -> None:
        self._cache = cache
        self._closed = False
        self._scope = scope
        self._invalidate_concurrent = invalidate_concurrent

    def _close(self) -> None:
        self._closed = True

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("ScopedGlobalMutation cannot be used after its global_mutation_scope exits")

    @property
    def scope(self) -> ClientCacheScope:
        """Returns the client cache scope captured when the global mutation scope opened."""
        return self._scope

    def peek_active_entries(self) -> list[tuple[K, V]]:
        """Returns `(key, value)` pairs currently stored in the captured scope without mutating cache."""
        self._ensure_open()
        return self._cache.peek_active_entries(scope=self._scope)

    def transform_active_entries(self, *, updater: Callable[[V], V | None]) -> int:
        """Transforms stored entries in the captured scope, returning how many entries were updated."""
        self._ensure_open()
        return self._cache.transform_active_entries(updater=updater, scope=self._scope)

    def clear(self) -> bool:
        """Clears all authoritative and fallback cache state when the captured scope still matches."""
        self._ensure_open()
        return self._cache.clear(scope=self._scope)

    def invalidate_concurrent_mutations(self) -> int:
        """Invalidates in-flight loads and overlapping same-scope key mutations, returning the tainted key count."""
        self._ensure_open()
        return self._invalidate_concurrent()


class AuthoritativeCache[K: Hashable, V]:
    """Startup-preloaded authoritative key-value cache with per-key mutation locking and unpreloaded fallback."""

    def __init__(
        self,
        *,
        default_factory: Callable[[K], V],
        is_default: Callable[[V], bool] | None = None,
        scope_provider: Callable[[], ClientCacheScope] | None = None,
    ) -> None:
        self._default_factory = default_factory
        self._is_default = is_default
        self._scope_provider = scope_provider
        self._locks: KeyedAsyncLock[K] = KeyedAsyncLock()
        self._loaded_scope: ClientCacheScope | None = None
        self._entries: dict[K, V] = {}
        self._dirty: set[K] = set()
        self._fallback: dict[tuple[ClientCacheScope, K], V] = {}
        self._inflight: dict[K, object] = {}
        self._active_mutations: dict[K, ClientCacheScope] = {}
        self._active_global_mutations: dict[object, ClientCacheScope] = {}
        self._global_invalidation_epoch: int = 0
        self._global_op_watchers: dict[object, tuple[ClientCacheScope, set[K]]] = {}

    def _current_scope(self) -> ClientCacheScope:
        if self._scope_provider is not None:
            return self._scope_provider()
        # Look up dynamically so tests monkeypatching data.client affect existing singleton caches.
        return client.get_client_cache_scope()

    def _record_mutation(self, *, key: K, scope: ClientCacheScope) -> None:
        for watcher_scope, touched in self._global_op_watchers.values():
            if watcher_scope == scope:
                touched.add(key)

    def _active_mutations_in_scope(self, *, scope: ClientCacheScope) -> set[K]:
        return {key for key, mut_scope in self._active_mutations.items() if mut_scope == scope}

    def _has_active_global_mutation(self, *, scope: ClientCacheScope) -> bool:
        return any(mut_scope == scope for mut_scope in self._active_global_mutations.values())

    def _record_global_invalidation(self) -> None:
        # Advance the epoch and drop in-flight per-key loads so pre-mutation snapshots cannot commit later.
        self._global_invalidation_epoch += 1
        self._inflight.clear()

    def _matches_active_scope(self, *, scope: ClientCacheScope | None) -> ClientCacheScope | None:
        active_scope = self._current_scope()
        if scope is not None and active_scope != scope:
            return None
        return active_scope

    def _is_sparse_default(self, value: V) -> bool:
        return self._is_default is not None and self._is_default(value)

    def _store_authoritative(self, *, key: K, value: V) -> None:
        if self._is_sparse_default(value):
            self._entries.pop(key, None)
        else:
            self._entries[key] = value
        self._dirty.discard(key)

    def _lookup_in_scope(self, *, scope: ClientCacheScope, key: K) -> V | _Missing:
        if self._loaded_scope == scope:
            if key in self._dirty:
                return _MISSING
            stored = self._entries.get(key, _MISSING)
            if not isinstance(stored, _Missing):
                return stored
            return self._default_factory(key)

        return self._fallback.get((scope, key), _MISSING)

    def _probe(
        self,
        *,
        scope: ClientCacheScope,
        key: K,
        is_valid: Callable[[V], bool] | None,
    ) -> tuple[Literal["hit"], V] | tuple[Literal["bypass", "miss"], None]:
        cached = self._lookup_in_scope(scope=scope, key=key)
        if isinstance(cached, _Missing):
            return "miss", None
        if is_valid is None or is_valid(cached):
            return "hit", cached
        if self._loaded_scope == scope:
            return "bypass", None
        return "miss", None

    def is_loaded(self) -> bool:
        """Returns True when the authoritative snapshot is loaded for the active client scope."""
        return self._loaded_scope == self._current_scope()

    def peek(self, key: K) -> tuple[Literal[True], V] | tuple[Literal[False], None]:
        """Synchronously returns `(found, value)` for `key` in the active scope, or `(False, None)`."""
        cached = self._lookup_in_scope(scope=self._current_scope(), key=key)
        if isinstance(cached, _Missing):
            return False, None
        return True, cached

    def peek_active_entries(
        self,
        *,
        scope: ClientCacheScope | None = None,
    ) -> list[tuple[K, V]]:
        """Synchronously returns `(key, value)` pairs currently stored in the active scope without mutating cache."""
        active_scope = self._matches_active_scope(scope=scope)
        if active_scope is None:
            return []

        if self._loaded_scope == active_scope:
            return list(self._entries.items())

        return [
            (fallback_key[1], value)
            for fallback_key, value in self._fallback.items()
            if fallback_key[0] == active_scope
        ]

    async def load_all(self, *, loader: Callable[[], Awaitable[Mapping[K, V]]]) -> bool:
        """Loads the authoritative snapshot for the active scope; returns False on scope change or global overlap."""
        scope = self._current_scope()
        start_epoch = self._global_invalidation_epoch
        touched = self._active_mutations_in_scope(scope=scope)
        # Key each watcher by a unique identity token so overlapping global ops remove only themselves.
        token = object()
        self._global_op_watchers[token] = (scope, touched)
        try:
            loaded = await loader()
            # Discard the snapshot if scope changed, a global invalidation ran mid-load, or a
            # same-scope global mutation is still open (its DB commit could finish after this check).
            if (
                self._current_scope() != scope
                or self._global_invalidation_epoch != start_epoch
                or self._has_active_global_mutation(scope=scope)
            ):
                return False

            tainted = touched | self._active_mutations_in_scope(scope=scope)
            self._entries = dict(loaded)
            self._loaded_scope = scope
            self._dirty.clear()
            self._fallback.clear()
            self._inflight.clear()
            for key in tainted:
                self._entries.pop(key, None)
                self._dirty.add(key)
            return True
        finally:
            self._global_op_watchers.pop(token, None)

    async def get_or_load(
        self,
        key: K,
        *,
        loader: Callable[[], Awaitable[V | None]],
        is_valid: Callable[[V], bool] | None = None,
        on_hit: Callable[[], None] | None = None,
        on_miss: Callable[[], None] | None = None,
    ) -> V:
        """Returns a cached value for `key`, or runs `loader()` while guarding against stale writes."""
        scope = self._current_scope()
        probe = self._probe(scope=scope, key=key, is_valid=is_valid)
        if probe[0] == "hit":
            if on_hit is not None:
                on_hit()
            return probe[1]

        bypass = probe[0] == "bypass"
        if not bypass:
            async with self._locks.acquire(key):
                scope = self._current_scope()
                probe = self._probe(scope=scope, key=key, is_valid=is_valid)
                if probe[0] == "hit":
                    if on_hit is not None:
                        on_hit()
                    return probe[1]
                if probe[0] == "bypass":
                    bypass = True
                else:
                    if on_miss is not None:
                        on_miss()
                    token = object()
                    self._inflight[key] = token
                    try:
                        loaded = await loader()
                    finally:
                        still_current = self._inflight.get(key) is token
                        if still_current:
                            self._inflight.pop(key, None)

                    resolved = self._default_factory(key) if loaded is None else loaded
                    # Skip caching while a same-scope global mutation is open so a pre-transaction
                    # read cannot populate an entry before the global commit finishes.
                    if (
                        still_current
                        and self._current_scope() == scope
                        and not self._has_active_global_mutation(scope=scope)
                    ):
                        if self._loaded_scope == scope:
                            if loaded is None:
                                self._entries.pop(key, None)
                                self._dirty.discard(key)
                            else:
                                self._store_authoritative(key=key, value=loaded)
                        else:
                            self._fallback[(scope, key)] = resolved
                    return resolved

        if on_miss is not None:
            on_miss()
        loaded = await loader()
        return self._default_factory(key) if loaded is None else loaded

    def set(
        self,
        key: K,
        *,
        value: V,
        scope: ClientCacheScope | None = None,
    ) -> bool:
        """Stores `value` for `key` when `scope` still matches the active client scope."""
        active_scope = self._matches_active_scope(scope=scope)
        if active_scope is None:
            return False

        self._record_mutation(key=key, scope=active_scope)
        self._inflight.pop(key, None)
        if self._loaded_scope == active_scope:
            self._store_authoritative(key=key, value=value)
        else:
            self._fallback[(active_scope, key)] = value
        return True

    def delete(
        self,
        key: K,
        *,
        scope: ClientCacheScope | None = None,
    ) -> bool:
        """Removes `key`'s persisted entry (reverting to default) when `scope` still matches."""
        active_scope = self._matches_active_scope(scope=scope)
        if active_scope is None:
            return False

        self._record_mutation(key=key, scope=active_scope)
        self._inflight.pop(key, None)
        if self._loaded_scope == active_scope:
            self._entries.pop(key, None)
            self._dirty.discard(key)
        else:
            self._fallback[(active_scope, key)] = self._default_factory(key)
        return True

    def update_if_cached(
        self,
        key: K,
        *,
        updater: Callable[[V], V | None],
        scope: ClientCacheScope | None = None,
    ) -> bool:
        """Applies a partial in-place update when `key` is clean in authoritative mode or cached in fallback."""
        active_scope = self._matches_active_scope(scope=scope)
        if active_scope is None:
            return False

        self._record_mutation(key=key, scope=active_scope)
        # Clear any in-flight loader token before early exits so a pre-commit get_or_load
        # cannot overwrite or negatively cache a post-commit update on a dirty or uncached key.
        self._inflight.pop(key, None)

        if self._loaded_scope == active_scope:
            if key in self._dirty:
                return False
            stored = self._entries.get(key, _MISSING)
            current = self._default_factory(key) if isinstance(stored, _Missing) else stored
            updated = updater(current)
            if updated is None:
                return False
            self._store_authoritative(key=key, value=updated)
            return True

        fallback_key = (active_scope, key)
        stored = self._fallback.get(fallback_key, _MISSING)
        if isinstance(stored, _Missing):
            return False
        updated = updater(stored)
        if updated is None:
            return False
        self._fallback[fallback_key] = updated
        return True

    def transform_active_entries(
        self,
        *,
        updater: Callable[[V], V | None],
        scope: ClientCacheScope | None = None,
    ) -> int:
        """Transforms stored entries in the active scope, returning how many entries were updated."""
        active_scope = self._matches_active_scope(scope=scope)
        if active_scope is None:
            return 0

        self._record_global_invalidation()
        updated_count = 0
        if self._loaded_scope == active_scope:
            for key, value in list(self._entries.items()):
                updated = updater(value)
                if updated is not None:
                    self._store_authoritative(key=key, value=updated)
                    updated_count += 1
            return updated_count

        for fallback_key, value in list(self._fallback.items()):
            if fallback_key[0] != active_scope:
                continue
            updated = updater(value)
            if updated is not None:
                self._fallback[fallback_key] = updated
                updated_count += 1
        return updated_count

    def invalidate(
        self,
        key: K,
        *,
        scope: ClientCacheScope | None = None,
    ) -> bool:
        """Marks `key` dirty in authoritative mode or drops its fallback entry when `scope` still matches."""
        active_scope = self._matches_active_scope(scope=scope)
        if active_scope is None:
            return False

        self._record_mutation(key=key, scope=active_scope)
        self._inflight.pop(key, None)
        if self._loaded_scope == active_scope:
            existing = self._entries.pop(key, _MISSING)
            had_entry = not isinstance(existing, _Missing)
            was_clean = key not in self._dirty
            self._dirty.add(key)
            return had_entry or was_clean
        existing_fallback = self._fallback.pop((active_scope, key), _MISSING)
        return not isinstance(existing_fallback, _Missing)

    def clear(self, *, scope: ClientCacheScope | None = None) -> bool:
        """Clears all authoritative and fallback cache state when `scope` still matches."""
        if self._matches_active_scope(scope=scope) is None:
            return False

        self._record_global_invalidation()
        self._loaded_scope = None
        self._entries.clear()
        self._dirty.clear()
        self._fallback.clear()
        return True

    @asynccontextmanager
    async def mutation_scope(self, key: K) -> AsyncIterator[ScopedKeyMutation[K, V]]:
        """Acquires `key`'s mutation lock, tracks concurrent mutations, and yields a scoped handle."""
        # Lock boundary: serialize all mutations on `key` so write-throughs stay ordered.
        async with self._locks.acquire(key):
            scope = self._current_scope()
            start_global_epoch = self._global_invalidation_epoch
            self._active_mutations[key] = scope
            self._record_mutation(key=key, scope=scope)
            handle = ScopedKeyMutation(
                cache=self,
                key=key,
                scope=scope,
                global_invalidation_epoch=start_global_epoch,
            )
            try:
                yield handle
            finally:
                # Close the handle before releasing the lock so escaped references cannot write unserialized.
                handle._close()
                self._active_mutations.pop(key, None)

    @asynccontextmanager
    async def global_mutation_scope(self) -> AsyncIterator[ScopedGlobalMutation[K, V]]:
        """Coordinates a global mutation with in-flight loads and overlapping same-scope key mutations."""
        scope = self._current_scope()
        touched = self._active_mutations_in_scope(scope=scope)
        # Key each watcher by a unique identity token so overlapping global ops remove only themselves.
        token = object()
        self._global_op_watchers[token] = (scope, touched)
        self._active_global_mutations[token] = scope

        def _invalidate_concurrent() -> int:
            if self._matches_active_scope(scope=scope) is None:
                return 0
            # Advance the global epoch even when no per-key mutations overlap so an in-flight
            # load_all or get_or_load cannot commit a pre-transaction snapshot afterward.
            self._record_global_invalidation()
            tainted = touched | self._active_mutations_in_scope(scope=scope)
            for key in tainted:
                self.invalidate(key, scope=scope)
            return len(tainted)

        handle = ScopedGlobalMutation(
            cache=self,
            scope=scope,
            invalidate_concurrent=_invalidate_concurrent,
        )
        try:
            yield handle
        finally:
            # Close the handle before clearing global scope tracking so escaped references cannot mutate cache.
            handle._close()
            self._active_global_mutations.pop(token, None)
            self._global_op_watchers.pop(token, None)
