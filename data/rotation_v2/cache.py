"""Authoritative in-memory cache for rotation v2 channel-to-rotation bindings."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import Final
from uuid import UUID

from data.client import ClientCacheScope
from data.common.cache import AuthoritativeCache
from data.metrics.constants import MetricName, MetricUserType
from data.rotation_v2.constants import RotationStatus
from data.rotation_v2.types import CachedRotationChannelBinding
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

    def __init__(self) -> None:
        self._cache: AuthoritativeCache[int, Mapping[int, CachedRotationChannelBinding]] = AuthoritativeCache(
            default_factory=lambda _server_id: _EMPTY_CHANNEL_BINDINGS,
            is_default=lambda bindings: not bindings,
        )

    def is_loaded(self) -> bool:
        """Returns True when the startup snapshot is loaded for the active DB client scope."""
        return self._cache.is_loaded()

    def lookup_binding(self, *, server_id: int, channel_id: int) -> tuple[bool, CachedRotationChannelBinding | None]:
        """Synchronously returns `(True, binding_or_none)` on cache hit, or `(False, None)` on miss."""
        found, bindings = self._cache.peek(server_id)
        if not found or bindings is None:
            return False, None
        return True, bindings.get(channel_id)

    def peek_server_bindings(self, *, server_id: int) -> dict[int, CachedRotationChannelBinding] | None:
        """Synchronously returns a copy of `{channel_id: binding}` for `server_id`, or `None` on miss."""
        found, bindings = self._cache.peek(server_id)
        if not found or bindings is None:
            return None
        return dict(bindings)

    def put_binding(
        self,
        binding: CachedRotationChannelBinding,
        *,
        scope: ClientCacheScope | None = None,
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

        return self._cache.update_if_cached(binding.server_id, updater=_apply, scope=scope)

    def put_server_bindings(
        self,
        *,
        server_id: int,
        bindings: tuple[CachedRotationChannelBinding, ...],
        scope: ClientCacheScope | None = None,
    ) -> bool:
        """Replaces the authoritative binding map for `server_id` (passing `()` negatively caches it)."""
        binding_map = _build_server_binding_map(server_id=server_id, bindings=bindings)
        return self._cache.set(server_id, value=binding_map, scope=scope)

    def set_status(
        self,
        *,
        server_id: int,
        rotation_id: UUID,
        status: RotationStatus,
        scope: ClientCacheScope | None = None,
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

        applied = self._cache.update_if_cached(server_id, updater=_apply, scope=scope)
        if not applied and missing_in_cached_server:
            self._cache.invalidate(server_id, scope=scope)
        return applied

    def delete_binding(
        self,
        *,
        server_id: int,
        rotation_id: UUID | None = None,
        channel_id: int | None = None,
        scope: ClientCacheScope | None = None,
    ) -> bool:
        """Removes cached bindings matching `rotation_id` or `channel_id`."""
        if rotation_id is None and channel_id is None:
            raise ValueError("Either rotation_id or channel_id must be provided")

        def _apply(
            current: Mapping[int, CachedRotationChannelBinding],
        ) -> Mapping[int, CachedRotationChannelBinding] | None:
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

        return self._cache.update_if_cached(server_id, updater=_apply, scope=scope)

    def invalidate_server(
        self,
        *,
        server_id: int,
        scope: ClientCacheScope | None = None,
    ) -> bool:
        """Marks `server_id` dirty in authoritative mode or evicts its fallback entry."""
        return self._cache.invalidate(server_id, scope=scope)

    def clear(self, *, scope: ClientCacheScope | None = None) -> bool:
        """Clears all authoritative and fallback channel-binding entries."""
        return self._cache.clear(scope=scope)

    async def load_all(
        self,
        *,
        loader: Callable[[], Awaitable[tuple[CachedRotationChannelBinding, ...]]],
    ) -> int:
        """Loads all server channel bindings into the authoritative snapshot and returns row count."""
        total = 0

        async def _load() -> dict[int, Mapping[int, CachedRotationChannelBinding]]:
            nonlocal total
            rows = await loader()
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

    async def get_or_load_server_bindings(
        self,
        *,
        server_id: int,
        loader: Callable[[], Awaitable[tuple[CachedRotationChannelBinding, ...]]],
    ) -> dict[int, CachedRotationChannelBinding]:
        """Returns `{channel_id: binding}` for `server_id`, invoking `loader` only on cache miss."""

        async def _load() -> Mapping[int, CachedRotationChannelBinding]:
            rows = await loader()
            return _build_server_binding_map(server_id=server_id, bindings=rows)

        resolved = await self._cache.get_or_load(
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
        return dict(resolved)

    async def get_or_load_binding(
        self,
        *,
        server_id: int,
        channel_id: int,
        loader: Callable[[], Awaitable[tuple[CachedRotationChannelBinding, ...]]],
    ) -> CachedRotationChannelBinding | None:
        """Returns the cached binding for `(server_id, channel_id)`, loading the server map on miss."""
        server_map = await self.get_or_load_server_bindings(server_id=server_id, loader=loader)
        return server_map.get(channel_id)
