"""Unit tests for `RotationChannelCache`."""

import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from data import client
from data.metrics.constants import MetricName, MetricUserType
from data.rotation_v2 import cache as v2_cache_module
from data.rotation_v2.cache import RotationChannelCache
from data.rotation_v2.constants import RotationStatus
from data.rotation_v2.types import CachedRotationChannelBinding


def _binding(
    *,
    server_id: int = 100,
    channel_id: int = 200,
    rotation_id=None,
    alias: str = "main",
    status: RotationStatus = RotationStatus.STOPPED,
) -> CachedRotationChannelBinding:
    return CachedRotationChannelBinding(
        server_id=server_id,
        channel_id=channel_id,
        rotation_id=rotation_id or uuid4(),
        alias=alias,
        status=status,
    )


def test_channel_cache_fallback_mutations_and_validation():
    cache = RotationChannelCache()
    b1 = _binding(server_id=100, channel_id=200, alias="main")

    # Uncached server misses and refuses partial put_binding/set_status/delete_binding
    assert cache.lookup_binding(server_id=100, channel_id=200) == (False, None)
    assert cache.peek_server_bindings(server_id=100) is None
    assert cache.put_binding(b1) is False
    assert cache.set_status(server_id=100, rotation_id=b1.rotation_id, status=RotationStatus.RUNNING) is False
    assert cache.delete_binding(server_id=100, rotation_id=b1.rotation_id) is False
    with pytest.raises(ValueError, match="Either rotation_id or channel_id"):
        cache.delete_binding(server_id=100)

    # Empty tuple negatively caches the server
    assert cache.put_server_bindings(server_id=100, bindings=()) is True
    assert cache.lookup_binding(server_id=100, channel_id=200) == (True, None)

    # Now put_binding updates the cached server and evicts stale channel on move
    assert cache.put_binding(b1) is True
    assert cache.lookup_binding(server_id=100, channel_id=200) == (True, b1)
    moved = _binding(server_id=100, channel_id=201, rotation_id=b1.rotation_id, alias="main")
    assert cache.put_binding(moved) is True
    assert cache.lookup_binding(server_id=100, channel_id=200) == (True, None)
    assert cache.lookup_binding(server_id=100, channel_id=201) == (True, moved)

    assert cache.set_status(server_id=100, rotation_id=b1.rotation_id, status=RotationStatus.RUNNING) is True
    _, updated = cache.lookup_binding(server_id=100, channel_id=201)
    assert updated is not None and updated.is_running is True

    assert cache.delete_binding(server_id=100, channel_id=201) is True
    assert cache.lookup_binding(server_id=100, channel_id=201) == (True, None)

    # Validation rejects mismatched server_id, duplicate channel_id, duplicate rotation_id
    with pytest.raises(ValueError, match="expected '100'"):
        cache.put_server_bindings(server_id=100, bindings=(_binding(server_id=999),))
    with pytest.raises(ValueError, match="Duplicate channel_id"):
        cache.put_server_bindings(server_id=100, bindings=(_binding(channel_id=200), _binding(channel_id=200)))
    dup_rot_id = uuid4()
    with pytest.raises(ValueError, match="Duplicate rotation_id"):
        cache.put_server_bindings(
            server_id=100,
            bindings=(
                _binding(channel_id=200, rotation_id=dup_rot_id),
                _binding(channel_id=201, rotation_id=dup_rot_id),
            ),
        )


async def test_channel_cache_load_all_scope_and_metrics(monkeypatch: pytest.MonkeyPatch):
    metric_calls: list[tuple[int, str, MetricUserType]] = []
    monkeypatch.setattr(
        v2_cache_module,
        "increment_metric",
        lambda *, server_id, metric_key, user_type: metric_calls.append((server_id, metric_key, user_type)),
    )

    gen = 1
    monkeypatch.setattr(client, "is_client_initialized", lambda: True)
    monkeypatch.setattr(client, "get_client_generation", lambda: gen)

    cache = RotationChannelCache()
    b1 = _binding(server_id=100, channel_id=200, alias="main", status=RotationStatus.RUNNING)
    b2 = _binding(server_id=200, channel_id=300, alias="side", status=RotationStatus.STOPPED)

    # Scope change mid-load discards the snapshot
    async def _stale_loader():
        nonlocal gen
        gen = 2
        return (b1,)

    assert await cache.load_all(loader=_stale_loader) == 0
    assert cache.is_loaded() is False

    # Normal load_all negatively caches empty servers and emits zero metrics on synchronous lookup
    assert await cache.load_all(loader=AsyncMock(return_value=(b1, b2))) == 2
    assert cache.is_loaded() is True
    assert cache.lookup_binding(server_id=100, channel_id=200) == (True, b1)
    assert cache.lookup_binding(server_id=999, channel_id=111) == (True, None)
    assert metric_calls == []

    # Async reads hit cache and emit HIT metrics without calling loader
    loader_mock = AsyncMock(return_value=(b1,))
    assert await cache.get_or_load_binding(server_id=100, channel_id=200, loader=loader_mock) == b1
    assert loader_mock.await_count == 0
    assert metric_calls == [(100, MetricName.CACHE_ROTATION_CHANNEL_HIT, MetricUserType.SYSTEM)]

    # Invalidated server misses, loads once under single-flight, and records MISS metric
    assert cache.invalidate_server(server_id=100) is True
    assert cache.lookup_binding(server_id=100, channel_id=200) == (False, None)
    load_started = asyncio.Event()
    load_release = asyncio.Event()
    call_count = 0

    async def _slow_loader():
        nonlocal call_count
        call_count += 1
        load_started.set()
        await load_release.wait()
        return (b1,)

    task_a = asyncio.create_task(cache.get_or_load_server_bindings(server_id=100, loader=_slow_loader))
    await load_started.wait()
    task_b = asyncio.create_task(cache.get_or_load_binding(server_id=100, channel_id=200, loader=_slow_loader))
    await asyncio.sleep(0)
    load_release.set()
    res_a, res_b = await asyncio.gather(task_a, task_b)
    assert res_a == {200: b1}
    assert res_b == b1
    assert call_count == 1
    assert cache.clear() is True
    assert cache.is_loaded() is False


async def test_channel_cache_concurrent_mutation_taints_only_touched_server():
    cache = RotationChannelCache()
    b1 = _binding(server_id=100, channel_id=200, alias="main")
    b1_updated = _binding(server_id=100, channel_id=201, rotation_id=b1.rotation_id, alias="main")
    b2 = _binding(server_id=200, channel_id=300, alias="side")

    load_started = asyncio.Event()
    load_release = asyncio.Event()

    async def _slow_load_all():
        load_started.set()
        await load_release.wait()
        return (b1, b2)

    load_task = asyncio.create_task(cache.load_all(loader=_slow_load_all))
    await load_started.wait()

    # Mutate server 100 while load_all is in flight; server 200 stays untouched.
    assert cache.put_server_bindings(server_id=100, bindings=(b1_updated,)) is True
    load_release.set()

    assert await load_task == 2
    assert cache.lookup_binding(server_id=100, channel_id=200) == (False, None)
    assert cache.lookup_binding(server_id=200, channel_id=300) == (True, b2)


@pytest.mark.parametrize("mode", ["authoritative_dirty", "fallback"])
@pytest.mark.parametrize("mutation", ["put_binding", "set_status", "delete_binding"])
async def test_channel_cache_concurrent_mutation_discards_inflight_get_or_load(
    mode: str,
    mutation: str,
):
    cache = RotationChannelCache()
    b1 = _binding(server_id=100, channel_id=200, alias="main", status=RotationStatus.STOPPED)
    b_new = _binding(server_id=100, channel_id=201, alias="new", status=RotationStatus.STOPPED)

    if mode == "authoritative_dirty":
        assert await cache.load_all(loader=AsyncMock(return_value=(b1,))) == 1
        assert cache.invalidate_server(server_id=100) is True

    started = asyncio.Event()
    release = asyncio.Event()

    async def _stale_loader():
        started.set()
        await release.wait()
        return (b1,)

    load_task = asyncio.create_task(cache.get_or_load_server_bindings(server_id=100, loader=_stale_loader))
    await started.wait()

    if mutation == "put_binding":
        assert cache.put_binding(b_new) is False
    elif mutation == "set_status":
        assert cache.set_status(server_id=100, rotation_id=b1.rotation_id, status=RotationStatus.RUNNING) is False
    else:
        assert cache.delete_binding(server_id=100, rotation_id=b1.rotation_id) is False

    release.set()
    await load_task

    # In-flight stale snapshot must not be committed after a concurrent mutation ran.
    assert cache.lookup_binding(server_id=100, channel_id=200) == (False, None)
    assert cache.lookup_binding(server_id=100, channel_id=201) == (False, None)


@pytest.mark.parametrize("mode", ["authoritative", "fallback"])
async def test_channel_cache_set_status_missing_rotation_invalidates_drifted_server(mode: str):
    cache = RotationChannelCache()
    existing = _binding(server_id=100, channel_id=200, alias="main", status=RotationStatus.STOPPED)
    missing_rot_id = uuid4()

    if mode == "authoritative":
        assert await cache.load_all(loader=AsyncMock(return_value=(existing,))) == 1
    else:
        assert cache.put_server_bindings(server_id=100, bindings=(existing,)) is True

    assert cache.lookup_binding(server_id=100, channel_id=200) == (True, existing)
    assert cache.set_status(server_id=100, rotation_id=missing_rot_id, status=RotationStatus.RUNNING) is False
    # Clean server entry must be invalidated so the next read reloads from DB.
    assert cache.lookup_binding(server_id=100, channel_id=200) == (False, None)
