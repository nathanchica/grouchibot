import logging
from collections.abc import Awaitable, Callable, Hashable, Mapping
from enum import Enum
from typing import Final, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from data import client
from data.client import ClientCacheScope
from data.common.errors import is_commit_ambiguous_error
from data.common.retry import run_transaction
from utils.lock import KeyedAsyncLock

logger = logging.getLogger("grouchibot.data.cache")


class _Missing(Enum):
    TOKEN = "missing"


# Single-member enum sentinel lets Pyright narrow cache hits to V without type: ignore.
_MISSING: Final[_Missing] = _Missing.TOKEN


def should_invalidate_cache_on_error(*, exc: BaseException) -> bool:
    """Returns True when `exc` is a non-Exception (e.g., cancellation) or ambiguous commit failure."""
    return not isinstance(exc, Exception) or is_commit_ambiguous_error(exc=exc)


class AuthoritativeCache[K: Hashable, V]:
    """Startup-preloaded authoritative key-value cache with per-key mutation locking and unpreloaded fallback."""

    def __init__(
        self,
        *,
        default_factory: Callable[[K], V],
        is_default: Callable[[V], bool] | None = None,
    ) -> None:
        self._default_factory = default_factory
        self._is_default = is_default
        self._locks: KeyedAsyncLock[K] = KeyedAsyncLock()
        self._loaded_scope: ClientCacheScope | None = None
        self._entries: dict[K, V] = {}
        self._dirty: set[K] = set()
        self._fallback: dict[tuple[ClientCacheScope, K], V] = {}
        self._inflight: dict[K, object] = {}
        self._active_mutations: dict[K, ClientCacheScope] = {}
        self._global_op_watchers: list[tuple[ClientCacheScope, set[K]]] = []

    def _record_mutation(self, *, key: K, scope: ClientCacheScope) -> None:
        for watcher_scope, touched in self._global_op_watchers:
            if watcher_scope == scope:
                touched.add(key)

    def _active_mutations_in_scope(self, *, scope: ClientCacheScope) -> set[K]:
        return {key for key, mut_scope in self._active_mutations.items() if mut_scope == scope}

    def is_loaded(self) -> bool:
        """Returns True when the authoritative snapshot is loaded for the active client scope."""
        return self._loaded_scope == client.get_client_cache_scope()

    def _matches_active_scope(self, *, scope: ClientCacheScope | None) -> ClientCacheScope | None:
        active_scope = client.get_client_cache_scope()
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

    def peek(self, key: K) -> tuple[Literal[True], V] | tuple[Literal[False], None]:
        """Synchronously returns `(found, value)` for `key` in the active scope, or `(False, None)`."""
        cached = self._lookup_in_scope(scope=client.get_client_cache_scope(), key=key)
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
        """Loads the authoritative snapshot for the active client scope, returning False if scope changed."""
        scope = client.get_client_cache_scope()
        touched = self._active_mutations_in_scope(scope=scope)
        watcher = (scope, touched)
        self._global_op_watchers.append(watcher)
        try:
            loaded = await loader()
            if client.get_client_cache_scope() != scope:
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
            self._global_op_watchers.remove(watcher)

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
        scope = client.get_client_cache_scope()
        probe = self._probe(scope=scope, key=key, is_valid=is_valid)
        if probe[0] == "hit":
            if on_hit is not None:
                on_hit()
            return probe[1]

        bypass = probe[0] == "bypass"
        if not bypass:
            async with self._locks.acquire(key):
                scope = client.get_client_cache_scope()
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
                    if still_current and client.get_client_cache_scope() == scope:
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

        updated_count = 0
        if self._loaded_scope == active_scope:
            for key, value in list(self._entries.items()):
                updated = updater(value)
                if updated is not None:
                    self._store_authoritative(key=key, value=updated)
                    updated_count += 1
            return updated_count

        self._inflight.clear()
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

        self._loaded_scope = None
        self._entries.clear()
        self._dirty.clear()
        self._fallback.clear()
        self._inflight.clear()
        return True

    @staticmethod
    def _invoke_ambiguous_error_safely(
        *,
        on_ambiguous_error: Callable[[ClientCacheScope], object] | None,
        scope: ClientCacheScope,
    ) -> None:
        if on_ambiguous_error is None:
            return
        try:
            on_ambiguous_error(scope)
        except Exception:
            # Never mask the original database, cancellation, or on_commit failure.
            logger.warning("Failed to run cache on_ambiguous_error callback", exc_info=True)

    async def run_serialized_mutation[R](
        self,
        key: K,
        *,
        runner: Callable[[], Awaitable[R]],
        on_commit: Callable[[R, ClientCacheScope], object],
        on_ambiguous_error: Callable[[ClientCacheScope], object] | None = None,
    ) -> R:
        """Serializes an arbitrary transactional runner under `key`'s lock and updates or invalidates cache."""
        # Lock boundary: serialize all mutations on `key` so write-throughs stay ordered.
        async with self._locks.acquire(key):
            scope = client.get_client_cache_scope()
            self._active_mutations[key] = scope
            self._record_mutation(key=key, scope=scope)
            try:
                try:
                    result = await runner()
                except BaseException as err:
                    # Clean rollbacks leave Postgres unchanged, so keep the cached state intact;
                    # ambiguous commits and cancellations mark only this key dirty for next-read reload.
                    if should_invalidate_cache_on_error(exc=err):
                        self.invalidate(key, scope=scope)
                        self._invoke_ambiguous_error_safely(
                            on_ambiguous_error=on_ambiguous_error,
                            scope=scope,
                        )
                    raise
                try:
                    on_commit(result, scope)
                except BaseException:
                    # The runner has already completed; if on_commit fails, invalidate so stale
                    # pre-commit cache state cannot survive.
                    self.invalidate(key, scope=scope)
                    self._invoke_ambiguous_error_safely(
                        on_ambiguous_error=on_ambiguous_error,
                        scope=scope,
                    )
                    raise
                return result
            finally:
                self._active_mutations.pop(key, None)

    async def run_mutation[R](
        self,
        key: K,
        *,
        operation: Callable[[AsyncSession], Awaitable[R]],
        on_commit: Callable[[R, ClientCacheScope], object],
        idempotent: bool = False,
        operation_name: str | None = None,
        on_ambiguous_error: Callable[[ClientCacheScope], object] | None = None,
    ) -> R:
        """Serializes a transactional mutation under `key`'s lock and writes through or invalidates safely."""
        return await self.run_serialized_mutation(
            key,
            runner=lambda: run_transaction(
                operation,
                idempotent=idempotent,
                operation_name=operation_name,
            ),
            on_commit=on_commit,
            on_ambiguous_error=on_ambiguous_error,
        )

    async def run_global_mutation[R](
        self,
        *,
        operation: Callable[[AsyncSession], Awaitable[R]],
        on_commit: Callable[[R, ClientCacheScope], bool],
        on_ambiguous_error: Callable[[ClientCacheScope], object] | None = None,
        idempotent: bool = False,
    ) -> R:
        """Runs a cross-key transaction, invalidating keys with concurrent mutations when `on_commit` mutates cache."""
        scope = client.get_client_cache_scope()
        touched = self._active_mutations_in_scope(scope=scope)
        watcher = (scope, touched)
        self._global_op_watchers.append(watcher)
        try:
            try:
                result = await run_transaction(operation, idempotent=idempotent)
            except BaseException as err:
                if should_invalidate_cache_on_error(exc=err):
                    if on_ambiguous_error is not None:
                        on_ambiguous_error(scope)
                    else:
                        self.clear(scope=scope)
                raise
            if on_commit(result, scope):
                for key in touched | self._active_mutations_in_scope(scope=scope):
                    self.invalidate(key, scope=scope)
            return result
        finally:
            self._global_op_watchers.remove(watcher)
