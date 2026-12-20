from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from data import client
from data.client import ClientCacheScope
from data.common.cache import AuthoritativeCache
from data.common.retry import run_read
from data.metrics.constants import MetricName, MetricUserType
from data.party.constants import PartyKind
from data.party.models import Party
from data.rotation.constants import RotationStatus
from data.rotation.executors import common as common_executors
from data.rotation.types import CachedChannelBinding, StickyChannelState
from utils.metrics import increment_metric

_EMPTY_CHANNEL_BINDINGS: Final[Mapping[int, CachedChannelBinding]] = MappingProxyType({})

_channel_binding_cache: AuthoritativeCache[int, Mapping[int, CachedChannelBinding]] = AuthoritativeCache(
    default_factory=lambda _server_id: _EMPTY_CHANNEL_BINDINGS,
    is_default=lambda bindings: not bindings,
)

# Tracks sticky claim board state per Discord channel, isolated to the active DB client scope.
_sticky_scope: ClientCacheScope | None = None
_sticky_states: dict[int, StickyChannelState] = {}


def _matches_active_scope(*, scope: ClientCacheScope | None) -> ClientCacheScope | None:
    """Returns the active client scope if `scope` is None or still matches it."""
    active_scope = client.get_client_cache_scope()
    if scope is not None and active_scope != scope:
        return None
    return active_scope


def _ensure_sticky_scope(*, scope: ClientCacheScope | None = None) -> ClientCacheScope | None:
    """Clears stale sticky entries when the DB client scope changes and returns the active scope."""
    global _sticky_scope
    active_scope = _matches_active_scope(scope=scope)
    if active_scope is None:
        return None
    if _sticky_scope != active_scope:
        _sticky_states.clear()
        _sticky_scope = active_scope
    return active_scope


def _remove_sticky_states(
    *,
    active_scope: ClientCacheScope,
    channel_id: int | None = None,
    rotation_id: UUID | None = None,
    server_id: int | None = None,
) -> bool:
    """Removes sticky entries matching any supplied filter when `active_scope` is current."""
    if _sticky_scope != active_scope or not _sticky_states:
        return False
    to_remove = [
        sticky_channel_id
        for sticky_channel_id, state in _sticky_states.items()
        if (channel_id is not None and sticky_channel_id == channel_id)
        or (rotation_id is not None and state.rotation_id == rotation_id)
        or (server_id is not None and state.server_id == server_id)
    ]
    for sticky_channel_id in to_remove:
        _sticky_states.pop(sticky_channel_id, None)
    return bool(to_remove)


def is_rotation_channel_cache_loaded() -> bool:
    """Returns True when the startup channel-binding cache is populated for the active client scope."""
    return _channel_binding_cache.is_loaded()


async def load_rotation_channel_cache() -> int:
    """Loads all channel-bound parties and rotations into the authoritative in-memory cache."""
    global _sticky_scope
    total = 0

    async def _load() -> dict[int, Mapping[int, CachedChannelBinding]]:
        nonlocal total

        async def _read(session: AsyncSession) -> list[CachedChannelBinding]:
            return await common_executors.select_all_channel_bindings(session=session)

        rows = await run_read(_read)
        grouped: dict[int, dict[int, CachedChannelBinding]] = {}
        total = 0
        for binding in rows:
            grouped.setdefault(binding.server_id, {})[binding.channel_id] = binding
            total += 1
        return {server_id: MappingProxyType(channel_map) for server_id, channel_map in grouped.items()}

    committed = await _channel_binding_cache.load_all(loader=_load)
    if not committed:
        return 0
    _sticky_states.clear()
    _sticky_scope = client.get_client_cache_scope()
    return total


def lookup_cached_channel_binding(*, server_id: int, channel_id: int) -> tuple[bool, CachedChannelBinding | None]:
    """Synchronously checks `(server_id, channel_id)` in memory without DB reads or metrics.

    Returns `(True, binding)` or `(True, None)` when the server's bindings are known in memory,
    or `(False, None)` when the cache is not loaded or the server is marked dirty.
    """
    found, bindings = _channel_binding_cache.peek(server_id)
    if not found or bindings is None:
        return False, None
    return True, bindings.get(channel_id)


def peek_cached_channel_binding(*, server_id: int, channel_id: int) -> CachedChannelBinding | None:
    """Synchronously returns the cached binding for `(server_id, channel_id)`, or `None`."""
    _, binding = lookup_cached_channel_binding(server_id=server_id, channel_id=channel_id)
    return binding


def peek_cached_server_channel_bindings(*, server_id: int) -> dict[int, CachedChannelBinding] | None:
    """Synchronously returns `{channel_id: CachedChannelBinding}` for `server_id`, or `None` if uncached/dirty."""
    found, bindings = _channel_binding_cache.peek(server_id)
    if not found or bindings is None:
        return None
    return dict(bindings)


async def _get_server_channel_bindings(*, server_id: int) -> Mapping[int, CachedChannelBinding]:
    async def _load() -> Mapping[int, CachedChannelBinding]:
        async def _read(session: AsyncSession) -> list[CachedChannelBinding]:
            return await common_executors.select_server_channel_bindings(session=session, server_id=server_id)

        rows = await run_read(_read)
        if not rows:
            return _EMPTY_CHANNEL_BINDINGS
        return MappingProxyType({binding.channel_id: binding for binding in rows})

    return await _channel_binding_cache.get_or_load(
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


async def get_cached_server_channel_bindings(*, server_id: int) -> dict[int, CachedChannelBinding]:
    """Returns `{channel_id: CachedChannelBinding}` for `server_id`, loading from DB only if uncached or dirty."""
    resolved = await _get_server_channel_bindings(server_id=server_id)
    return dict(resolved)


async def get_cached_channel_binding(*, server_id: int, channel_id: int) -> CachedChannelBinding | None:
    """Returns the cached `CachedChannelBinding` for `(server_id, channel_id)`, or `None` if unbound."""
    resolved = await _get_server_channel_bindings(server_id=server_id)
    return resolved.get(channel_id)


def put_cached_channel_binding(
    *,
    binding: CachedChannelBinding,
    scope: ClientCacheScope | None = None,
) -> bool:
    """Stores or updates `binding` in `binding.server_id`'s cached channel map when `scope` still matches."""
    active_scope = _matches_active_scope(scope=scope)
    if active_scope is None:
        return False

    # Keep sticky state only if it belongs to this same running rotation on this same channel.
    if _sticky_scope == active_scope and _sticky_states:
        stale_channel_ids = [
            sticky_channel_id
            for sticky_channel_id, state in _sticky_states.items()
            if (state.rotation_id == binding.party_id or sticky_channel_id == binding.channel_id)
            and not (
                binding.is_running_rotation
                and state.rotation_id == binding.party_id
                and sticky_channel_id == binding.channel_id
            )
        ]
        for sticky_channel_id in stale_channel_ids:
            _sticky_states.pop(sticky_channel_id, None)

    def _apply(current: Mapping[int, CachedChannelBinding]) -> Mapping[int, CachedChannelBinding]:
        updated = {
            cached_channel_id: existing
            for cached_channel_id, existing in current.items()
            if existing.party_id != binding.party_id and cached_channel_id != binding.channel_id
        }
        updated[binding.channel_id] = binding
        return MappingProxyType(updated)

    return _channel_binding_cache.update_if_cached(binding.server_id, updater=_apply, scope=active_scope)


def delete_cached_channel_binding(
    *,
    server_id: int,
    party_id: UUID | None = None,
    channel_id: int | None = None,
    scope: ClientCacheScope | None = None,
) -> bool:
    """Removes any cached binding matching `party_id` or `channel_id` for `server_id`."""
    if party_id is None and channel_id is None:
        raise ValueError("Either party_id or channel_id must be provided")

    active_scope = _matches_active_scope(scope=scope)
    if active_scope is None:
        return False

    _remove_sticky_states(active_scope=active_scope, channel_id=channel_id, rotation_id=party_id)

    def _apply(current: Mapping[int, CachedChannelBinding]) -> Mapping[int, CachedChannelBinding] | None:
        remaining = {
            cached_channel_id: existing
            for cached_channel_id, existing in current.items()
            if not (
                (party_id is not None and existing.party_id == party_id)
                or (channel_id is not None and cached_channel_id == channel_id)
            )
        }
        if len(remaining) == len(current):
            return None
        return MappingProxyType(remaining) if remaining else _EMPTY_CHANNEL_BINDINGS

    return _channel_binding_cache.update_if_cached(server_id, updater=_apply, scope=active_scope)


def sync_cached_party_channel_binding(
    *,
    party: Party,
    rotation_status: RotationStatus | None = None,
    scope: ClientCacheScope | None = None,
) -> bool:
    """Synchronizes the channel cache from a committed `Party` ORM row."""
    if party.channel_id is None:
        return delete_cached_channel_binding(server_id=party.server_id, party_id=party.id, scope=scope)

    party_kind = party.party_kind if party.party_kind is not None else PartyKind.STANDARD
    if party_kind is PartyKind.ROTATION:
        resolved_status = rotation_status
        if resolved_status is None:
            active_scope = _matches_active_scope(scope=scope)
            if active_scope is None:
                return False
            existing_map = peek_cached_server_channel_bindings(server_id=party.server_id)
            if existing_map is not None:
                for entry in existing_map.values():
                    if entry.party_id == party.id and entry.rotation_status is not None:
                        resolved_status = entry.rotation_status
                        break
            if resolved_status is None:
                if is_rotation_channel_cache_loaded():
                    invalidate_rotation_channel_cache(server_id=party.server_id, scope=active_scope)
                return False

        return put_cached_channel_binding(
            binding=CachedChannelBinding(
                server_id=party.server_id,
                channel_id=party.channel_id,
                party_id=party.id,
                party_kind=PartyKind.ROTATION,
                alias=party.alias,
                rotation_status=resolved_status,
            ),
            scope=scope,
        )

    return put_cached_channel_binding(
        binding=CachedChannelBinding(
            server_id=party.server_id,
            channel_id=party.channel_id,
            party_id=party.id,
            party_kind=PartyKind.STANDARD,
            alias=party.alias,
            rotation_status=None,
        ),
        scope=scope,
    )


def set_cached_rotation_status(
    *,
    server_id: int,
    rotation_id: UUID,
    status: RotationStatus,
    scope: ClientCacheScope | None = None,
) -> bool:
    """Updates a cached rotation's `rotation_status` (and clears sticky state when stopped)."""
    active_scope = _matches_active_scope(scope=scope)
    if active_scope is None:
        return False

    if status is RotationStatus.STOPPED:
        _remove_sticky_states(active_scope=active_scope, rotation_id=rotation_id)

    def _apply(current: Mapping[int, CachedChannelBinding]) -> Mapping[int, CachedChannelBinding] | None:
        updated = dict(current)
        changed = False
        for cached_channel_id, entry in current.items():
            if entry.party_id == rotation_id and entry.party_kind is PartyKind.ROTATION:
                updated[cached_channel_id] = replace(entry, rotation_status=status)
                changed = True
                break
        if not changed:
            return None
        return MappingProxyType(updated)

    return _channel_binding_cache.update_if_cached(server_id, updater=_apply, scope=active_scope)


def invalidate_rotation_channel_cache(
    *,
    server_id: int,
    scope: ClientCacheScope | None = None,
) -> bool:
    """Marks `server_id` dirty (or drops fallback entry) and clears its sticky state."""
    active_scope = _matches_active_scope(scope=scope)
    if active_scope is None:
        return False

    _remove_sticky_states(active_scope=active_scope, server_id=server_id)
    return _channel_binding_cache.invalidate(server_id, scope=active_scope)


def clear_rotation_channel_cache(*, scope: ClientCacheScope | None = None) -> None:
    """Clears all authoritative and fallback channel bindings and sticky channel states."""
    global _sticky_scope
    if _channel_binding_cache.clear(scope=scope):
        _sticky_states.clear()
        _sticky_scope = None


async def run_rotation_channel_mutation[R](
    *,
    server_id: int,
    operation: Callable[[AsyncSession], Awaitable[R]],
    on_commit: Callable[[R, ClientCacheScope], object],
    idempotent: bool = False,
    operation_name: str | None = None,
) -> R:
    """Serializes a `server_id` channel-binding transaction and writes through or invalidates on ambiguity."""
    return await _channel_binding_cache.run_mutation(
        server_id,
        operation=operation,
        on_commit=on_commit,
        idempotent=idempotent,
        operation_name=operation_name,
        on_ambiguous_error=lambda scope: delete_sticky_channel_state(server_id=server_id, scope=scope),
    )


def peek_sticky_channel_state(*, channel_id: int) -> StickyChannelState | None:
    """Synchronously returns the active-scope sticky state for `channel_id`, or `None` if untracked."""
    if _sticky_scope != client.get_client_cache_scope():
        return None
    return _sticky_states.get(channel_id)


def put_sticky_channel_state(
    *,
    state: StickyChannelState,
    scope: ClientCacheScope | None = None,
) -> bool:
    """Stores `state` for `state.channel_id` and removes any old channel entry for `state.rotation_id`."""
    active_scope = _ensure_sticky_scope(scope=scope)
    if active_scope is None:
        return False
    _remove_sticky_states(active_scope=active_scope, rotation_id=state.rotation_id)
    _sticky_states[state.channel_id] = state
    return True


def record_sticky_channel_message_seen(
    *,
    channel_id: int,
    message_id: int,
    scope: ClientCacheScope | None = None,
) -> StickyChannelState | None:
    """Updates `last_seen_message_id` for a tracked sticky channel, returning `None` if untracked."""
    if isinstance(message_id, bool) or not isinstance(message_id, int) or message_id <= 0:
        raise ValueError("message_id must be a positive integer")

    active_scope = _matches_active_scope(scope=scope)
    if active_scope is None or _sticky_scope != active_scope:
        return None

    current = _sticky_states.get(channel_id)
    if current is None:
        return None
    if message_id == current.sticky_message_id or message_id <= current.last_seen_message_id:
        return current

    updated = replace(current, last_seen_message_id=message_id)
    _sticky_states[channel_id] = updated
    return updated


def delete_sticky_channel_state(
    *,
    channel_id: int | None = None,
    rotation_id: UUID | None = None,
    server_id: int | None = None,
    scope: ClientCacheScope | None = None,
) -> bool:
    """Removes tracked sticky state matching `channel_id`, `rotation_id`, or `server_id`."""
    if channel_id is None and rotation_id is None and server_id is None:
        raise ValueError("At least one of channel_id, rotation_id, or server_id must be provided")

    active_scope = _matches_active_scope(scope=scope)
    if active_scope is None:
        return False

    return _remove_sticky_states(
        active_scope=active_scope,
        channel_id=channel_id,
        rotation_id=rotation_id,
        server_id=server_id,
    )
