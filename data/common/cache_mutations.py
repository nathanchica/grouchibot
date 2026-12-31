"""Transactional database and authoritative cache write-through orchestration helpers."""

import logging
from collections.abc import Awaitable, Callable, Hashable
from typing import cast, overload

from sqlalchemy.ext.asyncio import AsyncSession

from data.client import DbLifecycleState
from data.common.cache import AuthoritativeCache, ScopedGlobalMutation, ScopedKeyMutation
from data.common.errors import is_commit_ambiguous_error
from data.common.retry import run_transaction

logger = logging.getLogger("grouchibot.data.cache_mutations")


def should_invalidate_cache_on_error(*, exc: BaseException) -> bool:
    """Returns True when `exc` is a non-Exception (e.g., cancellation) or ambiguous commit failure."""
    return not isinstance(exc, Exception) or is_commit_ambiguous_error(exc=exc)


def invoke_ambiguous_error_safely(
    *,
    on_ambiguous_error: Callable[[DbLifecycleState], object] | None,
    lifecycle_state: DbLifecycleState,
) -> None:
    """Runs `on_ambiguous_error` without letting callback failures mask the original error."""
    if on_ambiguous_error is None:
        return
    try:
        on_ambiguous_error(lifecycle_state)
    except Exception:
        # Never mask the original database, cancellation, or on_commit failure.
        logger.warning("Failed to run cache on_ambiguous_error callback", exc_info=True)


async def run_serialized_cache_mutation[K: Hashable, V, R](
    cache: AuthoritativeCache[K, V],
    key: K,
    *,
    runner: Callable[[], Awaitable[R]],
    on_commit: Callable[[R, ScopedKeyMutation[K, V]], object],
    on_ambiguous_error: Callable[[DbLifecycleState], object] | None = None,
) -> R:
    """Serializes an arbitrary runner under `key`'s mutation scope and updates or invalidates cache."""
    # Lock boundary: keep the key lock held across both DB work and post-commit cache update.
    async with cache.mutation_scope(key) as tx:
        # Phase 1: run the external/DB operation. Clean rollbacks leave Postgres unchanged so
        # cached state stays intact; ambiguous commits and cancellations invalidate this key.
        try:
            result = await runner()
        except BaseException as err:
            if should_invalidate_cache_on_error(exc=err):
                tx.invalidate()
                invoke_ambiguous_error_safely(on_ambiguous_error=on_ambiguous_error, lifecycle_state=tx.lifecycle_state)
            raise

        # Phase 2: apply the post-commit cache update. Any failure here means the DB already
        # committed, so invalidate to prevent stale pre-commit cache state from surviving.
        try:
            on_commit(result, tx)
        except BaseException:
            tx.invalidate()
            invoke_ambiguous_error_safely(on_ambiguous_error=on_ambiguous_error, lifecycle_state=tx.lifecycle_state)
            raise
        return result


async def run_cached_transaction[K: Hashable, V, R](
    cache: AuthoritativeCache[K, V],
    key: K,
    *,
    operation: Callable[[AsyncSession], Awaitable[R]],
    on_commit: Callable[[R, ScopedKeyMutation[K, V]], object],
    idempotent: bool = False,
    operation_name: str | None = None,
    on_ambiguous_error: Callable[[DbLifecycleState], object] | None = None,
) -> R:
    """Serializes a transactional mutation under `key`'s lock and writes through or invalidates safely."""
    return await run_serialized_cache_mutation(
        cache,
        key,
        runner=lambda: run_transaction(
            operation,
            idempotent=idempotent,
            operation_name=operation_name,
        ),
        on_commit=on_commit,
        on_ambiguous_error=on_ambiguous_error,
    )


async def run_cached_global_transaction[K: Hashable, V, R](
    cache: AuthoritativeCache[K, V],
    *,
    operation: Callable[[AsyncSession], Awaitable[R]],
    on_commit: Callable[[R, ScopedGlobalMutation[K, V]], bool],
    idempotent: bool = False,
    operation_name: str | None = None,
    on_ambiguous_error: Callable[[DbLifecycleState], object] | None = None,
) -> R:
    """Runs a cross-key transaction, invalidating concurrent mutations on commit and clearing on ambiguous errors.

    `on_commit` must return `True` whenever the transaction modified persisted state (which triggers
    `tx.invalidate_concurrent_mutations()`), and `False` only for no-op commits. Do not base the return
    value on whether any cached entries happened to be transformed.
    """

    def _clear_and_notify(tx: ScopedGlobalMutation[K, V]) -> None:
        # Always clear the cache first so a failing callback cannot leave stale state behind.
        tx.clear()
        invoke_ambiguous_error_safely(on_ambiguous_error=on_ambiguous_error, lifecycle_state=tx.lifecycle_state)

    async with cache.global_mutation_scope() as tx:
        # Phase 1: run the cross-key transaction. Clear and notify only when commit outcome is uncertain.
        try:
            result = await run_transaction(
                operation,
                idempotent=idempotent,
                operation_name=operation_name,
            )
        except BaseException as err:
            if should_invalidate_cache_on_error(exc=err):
                _clear_and_notify(tx)
            raise

        # Phase 2: apply the post-commit cache update and invalidate overlapping same-lifecycle-state mutations.
        try:
            if on_commit(result, tx):
                tx.invalidate_concurrent_mutations()
        except BaseException:
            _clear_and_notify(tx)
            raise
        return result


@overload
async def save_through_cache[K: Hashable, V](
    cache: AuthoritativeCache[K, V],
    key: K,
    *,
    operation: Callable[[AsyncSession], Awaitable[V]],
    to_cache_value: None = None,
    idempotent: bool = False,
    operation_name: str | None = None,
    on_ambiguous_error: Callable[[DbLifecycleState], object] | None = None,
) -> V: ...


@overload
async def save_through_cache[K: Hashable, V, R](
    cache: AuthoritativeCache[K, V],
    key: K,
    *,
    operation: Callable[[AsyncSession], Awaitable[R]],
    to_cache_value: Callable[[R], V],
    idempotent: bool = False,
    operation_name: str | None = None,
    on_ambiguous_error: Callable[[DbLifecycleState], object] | None = None,
) -> R: ...


async def save_through_cache[K: Hashable, V, R](
    cache: AuthoritativeCache[K, V],
    key: K,
    *,
    operation: Callable[[AsyncSession], Awaitable[R]],
    to_cache_value: Callable[[R], V] | None = None,
    idempotent: bool = False,
    operation_name: str | None = None,
    on_ambiguous_error: Callable[[DbLifecycleState], object] | None = None,
) -> R:
    """Runs a transaction and replaces `key`'s cached entry with the committed result (optionally mapped)."""

    def _on_commit(result: R, tx: ScopedKeyMutation[K, V]) -> None:
        value = cast(V, result) if to_cache_value is None else to_cache_value(result)
        tx.set(value)

    return await run_cached_transaction(
        cache,
        key,
        operation=operation,
        on_commit=_on_commit,
        idempotent=idempotent,
        operation_name=operation_name,
        on_ambiguous_error=on_ambiguous_error,
    )


async def update_through_cache[K: Hashable, V, R](
    cache: AuthoritativeCache[K, V],
    key: K,
    *,
    operation: Callable[[AsyncSession], Awaitable[R]],
    updater: Callable[[V, R], V | None],
    idempotent: bool = False,
    operation_name: str | None = None,
    on_ambiguous_error: Callable[[DbLifecycleState], object] | None = None,
) -> R:
    """Runs a transaction and applies a partial in-place update when `key` is clean or cached."""

    def _on_commit(result: R, tx: ScopedKeyMutation[K, V]) -> None:
        tx.update_if_cached(updater=lambda current: updater(current, result))

    return await run_cached_transaction(
        cache,
        key,
        operation=operation,
        on_commit=_on_commit,
        idempotent=idempotent,
        operation_name=operation_name,
        on_ambiguous_error=on_ambiguous_error,
    )


async def delete_through_cache[K: Hashable, V, R](
    cache: AuthoritativeCache[K, V],
    key: K,
    *,
    operation: Callable[[AsyncSession], Awaitable[R]],
    idempotent: bool = False,
    operation_name: str | None = None,
    on_ambiguous_error: Callable[[DbLifecycleState], object] | None = None,
) -> R:
    """Runs a transaction and removes `key`'s persisted entry (reverting to default) on commit."""

    def _on_commit(_result: R, tx: ScopedKeyMutation[K, V]) -> None:
        tx.delete()

    return await run_cached_transaction(
        cache,
        key,
        operation=operation,
        on_commit=_on_commit,
        idempotent=idempotent,
        operation_name=operation_name,
        on_ambiguous_error=on_ambiguous_error,
    )
