"""Authoritative in-memory cache for rotation v2 channel-to-rotation bindings."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import Final, Literal
from uuid import UUID

from data.client import DbLifecycleState
from data.common.cache import AuthoritativeCache, ScopedKeyMutation
from data.common.cache_mutations import invoke_ambiguous_error_safely, run_serialized_cache_mutation
from data.common.retry import format_operation_name
from data.metrics.constants import MetricName, MetricUserType
from data.rotation_v2.constants import RotationStatus
from data.rotation_v2.protocols import (
    ChannelBindingsLoader,
    RotationUnitOfWork,
    RotationUnitOfWorkFactory,
)
from data.rotation_v2.types import CachedRotationChannelBinding
from data.rotation_v2.uow import (
    SqlAlchemyRotationUnitOfWork,
    UowRetryOutcome,
    run_uow_with_retry,
    run_uow_with_retry_outcome,
)
from utils.metrics import increment_metric

_EMPTY_CHANNEL_BINDINGS: Final[Mapping[int, CachedRotationChannelBinding]] = MappingProxyType({})


def _build_server_binding_map(
    *,
    server_id: int,
    bindings: tuple[CachedRotationChannelBinding, ...],
) -> Mapping[int, CachedRotationChannelBinding]:
    """Validates and converts one server's bindings into an immutable channel-keyed mapping."""
    if not bindings:
        return _EMPTY_CHANNEL_BINDINGS

    channel_map: dict[int, CachedRotationChannelBinding] = {}
    seen_rotation_ids: set[UUID] = set()
    for binding in bindings:
        if binding.server_id != server_id:
            raise ValueError(
                f"Binding for rotation '{binding.rotation_id}' belongs to server '{binding.server_id}', "
                f"expected '{server_id}'"
            )
        if binding.channel_id in channel_map:
            raise ValueError(f"Duplicate channel_id '{binding.channel_id}' for server '{server_id}'")
        if binding.rotation_id in seen_rotation_ids:
            raise ValueError(f"Duplicate rotation_id '{binding.rotation_id}' for server '{server_id}'")
        channel_map[binding.channel_id] = binding
        seen_rotation_ids.add(binding.rotation_id)
    return MappingProxyType(channel_map)


class RotationChannelCache:
    """In-memory authoritative cache storing only DB-backed rotation channel bindings."""

    def __init__(self, *, uow_factory: RotationUnitOfWorkFactory | None = None) -> None:
        self._uow_factory: RotationUnitOfWorkFactory = (
            uow_factory if uow_factory is not None else SqlAlchemyRotationUnitOfWork
        )
        self._cache: AuthoritativeCache[int, Mapping[int, CachedRotationChannelBinding]] = AuthoritativeCache(
            default_factory=lambda _server_id: _EMPTY_CHANNEL_BINDINGS,
            is_default=lambda bindings: not bindings,
        )

    async def _load_all_from_uow(self) -> tuple[CachedRotationChannelBinding, ...]:
        return await run_uow_with_retry(
            lambda uow: uow.rotations.list_channel_bindings(),
            uow_factory=self._uow_factory,
            idempotent=True,
            operation_name="rotation_v2.load_all_channel_bindings",
        )

    async def _load_server_from_uow(self, *, server_id: int) -> tuple[CachedRotationChannelBinding, ...]:
        return await run_uow_with_retry(
            lambda uow: uow.rotations.list_channel_bindings(server_id=server_id),
            uow_factory=self._uow_factory,
            idempotent=True,
            operation_name="rotation_v2.load_server_channel_bindings",
        )

    def is_loaded(self) -> bool:
        """Returns True when the startup snapshot is loaded for the active DB client lifecycle state."""
        return self._cache.is_loaded()

    def lookup_binding(
        self,
        *,
        server_id: int,
        channel_id: int,
    ) -> tuple[Literal[True], CachedRotationChannelBinding | None] | tuple[Literal[False], None]:
        """Synchronously returns `(True, binding_or_none)` on cache hit, or `(False, None)` on miss."""
        peek = self._cache.peek(server_id)
        if peek[0] is False:
            return False, None
        return True, peek[1].get(channel_id)

    def peek_binding(self, *, server_id: int, channel_id: int) -> CachedRotationChannelBinding | None:
        """Synchronously returns the cached binding for `(server_id, channel_id)`, or `None`."""
        _, binding = self.lookup_binding(server_id=server_id, channel_id=channel_id)
        return binding

    def peek_server_bindings(self, *, server_id: int) -> dict[int, CachedRotationChannelBinding] | None:
        """Synchronously returns a copy of `{channel_id: binding}` for `server_id`, or `None` on miss."""
        peek = self._cache.peek(server_id)
        if peek[0] is False:
            return None
        return dict(peek[1])

    def put_binding(
        self,
        binding: CachedRotationChannelBinding,
        *,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> bool:
        """Stores `binding` when `binding.server_id` is already cached, evicting stale channel/rotation keys."""

        def _apply(
            current: Mapping[int, CachedRotationChannelBinding],
        ) -> Mapping[int, CachedRotationChannelBinding]:
            updated = {
                cached_channel_id: existing
                for cached_channel_id, existing in current.items()
                if existing.rotation_id != binding.rotation_id and cached_channel_id != binding.channel_id
            }
            updated[binding.channel_id] = binding
            return MappingProxyType(updated)

        return self._cache.update_if_cached(binding.server_id, updater=_apply, lifecycle_state=lifecycle_state)

    def put_server_bindings(
        self,
        *,
        server_id: int,
        bindings: tuple[CachedRotationChannelBinding, ...],
        lifecycle_state: DbLifecycleState | None = None,
    ) -> bool:
        """Replaces the authoritative binding map for `server_id` (passing `()` negatively caches it)."""
        binding_map = _build_server_binding_map(server_id=server_id, bindings=bindings)
        return self._cache.set(server_id, value=binding_map, lifecycle_state=lifecycle_state)

    def set_status(
        self,
        *,
        server_id: int,
        rotation_id: UUID,
        status: RotationStatus,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> bool:
        """Updates a cached rotation's running or stopped status, invalidating drifted clean server maps."""
        missing_in_cached_server = False

        def _apply(
            current: Mapping[int, CachedRotationChannelBinding],
        ) -> Mapping[int, CachedRotationChannelBinding] | None:
            nonlocal missing_in_cached_server
            updated = dict(current)
            changed = False
            for cached_channel_id, entry in current.items():
                if entry.rotation_id == rotation_id:
                    updated[cached_channel_id] = replace(entry, status=status)
                    changed = True
                    break
            if not changed:
                # Reaching _apply means the server entry is clean/cached, so a missing ID signals cache drift.
                missing_in_cached_server = True
                return None
            return MappingProxyType(updated)

        applied = self._cache.update_if_cached(server_id, updater=_apply, lifecycle_state=lifecycle_state)
        if not applied and missing_in_cached_server:
            self._cache.invalidate(server_id, lifecycle_state=lifecycle_state)
        return applied

    def delete_binding(
        self,
        *,
        server_id: int,
        rotation_id: UUID | None = None,
        channel_id: int | None = None,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> bool:
        """Removes cached bindings matching `rotation_id` or `channel_id`, invalidating on two-selector drift."""
        if rotation_id is None and channel_id is None:
            raise ValueError("Either rotation_id or channel_id must be provided")

        drifted_in_cached_server = False

        def _apply(
            current: Mapping[int, CachedRotationChannelBinding],
        ) -> Mapping[int, CachedRotationChannelBinding] | None:
            nonlocal drifted_in_cached_server
            # When both selectors are given, invalidate the server map if either selector
            # disagrees with the cached binding instead of deleting the wrong entry or
            # leaving the server map clean after partial drift.
            if rotation_id is not None and channel_id is not None:
                channel_entry = current.get(channel_id)
                if channel_entry is not None and channel_entry.rotation_id != rotation_id:
                    drifted_in_cached_server = True
                    return None
                if any(
                    existing.rotation_id == rotation_id and cached_channel_id != channel_id
                    for cached_channel_id, existing in current.items()
                ):
                    drifted_in_cached_server = True
                    return None
            remaining = {
                cached_channel_id: existing
                for cached_channel_id, existing in current.items()
                if not (
                    (rotation_id is not None and existing.rotation_id == rotation_id)
                    or (channel_id is not None and cached_channel_id == channel_id)
                )
            }
            if len(remaining) == len(current):
                return None
            return MappingProxyType(remaining) if remaining else _EMPTY_CHANNEL_BINDINGS

        applied = self._cache.update_if_cached(server_id, updater=_apply, lifecycle_state=lifecycle_state)
        if not applied and drifted_in_cached_server:
            self._cache.invalidate(server_id, lifecycle_state=lifecycle_state)
        return applied

    def invalidate_server(
        self,
        *,
        server_id: int,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> bool:
        """Marks `server_id` dirty in authoritative mode or evicts its fallback entry."""
        return self._cache.invalidate(server_id, lifecycle_state=lifecycle_state)

    def clear(self, *, lifecycle_state: DbLifecycleState | None = None) -> bool:
        """Clears all authoritative and fallback channel-binding entries."""
        return self._cache.clear(lifecycle_state=lifecycle_state)

    async def load_all(
        self,
        *,
        loader: ChannelBindingsLoader | None = None,
    ) -> int:
        """Loads all server channel bindings into the authoritative snapshot and returns row count."""
        effective_loader = loader if loader is not None else self._load_all_from_uow
        total = 0

        async def _load() -> dict[int, Mapping[int, CachedRotationChannelBinding]]:
            nonlocal total
            rows = await effective_loader()
            grouped: dict[int, list[CachedRotationChannelBinding]] = {}
            for binding in rows:
                grouped.setdefault(binding.server_id, []).append(binding)
            total = len(rows)
            return {
                server_id: _build_server_binding_map(server_id=server_id, bindings=tuple(server_rows))
                for server_id, server_rows in grouped.items()
            }

        committed = await self._cache.load_all(loader=_load)
        return total if committed else 0

    async def _get_or_load_server_mapping(
        self,
        *,
        server_id: int,
        loader: ChannelBindingsLoader | None = None,
    ) -> Mapping[int, CachedRotationChannelBinding]:
        effective_loader = loader if loader is not None else (lambda: self._load_server_from_uow(server_id=server_id))

        async def _load() -> Mapping[int, CachedRotationChannelBinding]:
            rows = await effective_loader()
            return _build_server_binding_map(server_id=server_id, bindings=rows)

        return await self._cache.get_or_load(
            server_id,
            loader=_load,
            on_hit=lambda: increment_metric(
                server_id=server_id,
                metric_key=MetricName.CACHE_ROTATION_CHANNEL_HIT,
                user_type=MetricUserType.SYSTEM,
            ),
            on_miss=lambda: increment_metric(
                server_id=server_id,
                metric_key=MetricName.CACHE_ROTATION_CHANNEL_MISS,
                user_type=MetricUserType.SYSTEM,
            ),
        )

    async def get_or_load_server_bindings(
        self,
        *,
        server_id: int,
        loader: ChannelBindingsLoader | None = None,
    ) -> dict[int, CachedRotationChannelBinding]:
        """Returns `{channel_id: binding}` for `server_id`, invoking `loader` (or UoW) only on cache miss."""
        resolved = await self._get_or_load_server_mapping(server_id=server_id, loader=loader)
        return dict(resolved)

    async def get_or_load_binding(
        self,
        *,
        server_id: int,
        channel_id: int,
        loader: ChannelBindingsLoader | None = None,
    ) -> CachedRotationChannelBinding | None:
        """Returns the cached binding for `(server_id, channel_id)`, loading the server map on miss."""
        server_map = await self._get_or_load_server_mapping(server_id=server_id, loader=loader)
        return server_map.get(channel_id)

    async def run_mutation[R](
        self,
        *,
        server_id: int,
        operation: Callable[[RotationUnitOfWork], Awaitable[R]],
        on_commit: Callable[[R, DbLifecycleState], object],
        idempotent: bool = False,
        operation_name: str | None = None,
        on_ambiguous_error: Callable[[DbLifecycleState], object] | None = None,
        uow_factory: RotationUnitOfWorkFactory | None = None,
    ) -> R:
        """Serializes a `server_id` UoW mutation under the server lock and updates or invalidates cache.

        `on_commit` runs only when the returning attempt called `await uow.commit()`. If an earlier
        retry attempt committed or failed ambiguously and the final attempt returned without committing,
        the server cache is invalidated and `on_ambiguous_error` is invoked instead.

        Because the per-server lock is non-reentrant, `operation` must read from `uow` rather than
        calling `get_or_load_*` or nesting `run_mutation` for the same `server_id`, and should avoid
        slow external or Discord I/O while holding the lock.
        """
        effective_factory = uow_factory if uow_factory is not None else self._uow_factory
        resolved_name = format_operation_name(operation, operation_name=operation_name)

        def _on_outcome(
            outcome: UowRetryOutcome[R],
            tx: ScopedKeyMutation[int, Mapping[int, CachedRotationChannelBinding]],
        ) -> None:
            if outcome.committed:
                on_commit(outcome.value, tx.lifecycle_state)
                return
            if outcome.had_ambiguous_commit:
                # An earlier retry attempt committed or failed ambiguously before a later attempt
                # returned cleanly without committing, so cached state can no longer be trusted.
                tx.invalidate()
                invoke_ambiguous_error_safely(
                    on_ambiguous_error=on_ambiguous_error,
                    lifecycle_state=tx.lifecycle_state,
                )

        outcome = await run_serialized_cache_mutation(
            self._cache,
            server_id,
            runner=lambda: run_uow_with_retry_outcome(
                operation,
                uow_factory=effective_factory,
                idempotent=idempotent,
                operation_name=resolved_name,
            ),
            on_commit=_on_outcome,
            on_ambiguous_error=on_ambiguous_error,
        )
        return outcome.value


_default_channel_cache: Final[RotationChannelCache] = RotationChannelCache()


def get_rotation_channel_cache() -> RotationChannelCache:
    """Returns the process-wide default `RotationChannelCache` instance."""
    return _default_channel_cache


def clear_rotation_channel_cache(*, lifecycle_state: DbLifecycleState | None = None) -> bool:
    """Clears the process-wide default `RotationChannelCache` instance."""
    return _default_channel_cache.clear(lifecycle_state=lifecycle_state)


async def load_rotation_channel_cache() -> int:
    """Preloads all rotation channel bindings into the process-wide default cache."""
    return await _default_channel_cache.load_all()
