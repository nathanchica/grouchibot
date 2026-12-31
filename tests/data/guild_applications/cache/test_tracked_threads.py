"""Unit tests for the guild applications tracked thread index."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from data.guild_applications.cache.index_common import TrackedApplicationThread
from data.guild_applications.cache.tracked_threads import TrackedThreadIndex
from tests.data.guild_applications.cache.helpers import make_thread


async def test_tracked_thread_index_lifecycle_eviction_and_recovery():
    lifecycle_id = 1
    index = TrackedThreadIndex(lifecycle_state_provider=lambda: (True, lifecycle_id))
    t1 = make_thread(thread_id=701, server_id=100, application_id=1, applicant_user_id=201)
    t2 = make_thread(thread_id=702, server_id=100, application_id=2, applicant_user_id=201)
    t3 = make_thread(thread_id=703, server_id=200, application_id=3, applicant_user_id=202)

    assert index.lookup_thread(thread_id=701) == (False, None)
    assert index.peek_application_thread_id(application_id=1) is None

    # Concurrent put during load_all taints t1 so it is excluded from the rebuilt reverse map.
    load_started = asyncio.Event()
    load_release = asyncio.Event()

    async def _slow_load() -> list[TrackedApplicationThread]:
        load_started.set()
        await load_release.wait()
        return [t1, t2, t3]

    load_task = asyncio.create_task(index.load_all(loader=_slow_load))
    await load_started.wait()
    assert index.put_thread(entry=make_thread(thread_id=701, server_id=100, application_id=1, applicant_user_id=201))
    load_release.set()
    assert await load_task == 3
    assert index.is_loaded() is True
    assert index.lookup_thread(thread_id=701) == (False, None)
    assert index.peek_application_thread_id(application_id=1) is None
    assert index.lookup_thread(thread_id=702) == (True, t2)
    assert index.peek_application_thread_id(application_id=2) == 702
    assert index.lookup_thread(thread_id=999) == (True, None)

    # put_thread replacing an application's thread_id marks the old thread authoritatively absent.
    t2_recovered = make_thread(thread_id=720, server_id=100, application_id=2, applicant_user_id=201)
    assert index.put_thread(entry=t2_recovered) is True
    assert index.lookup_thread(thread_id=702) == (True, None)
    assert index.lookup_thread(thread_id=720) == (True, t2_recovered)
    assert index.peek_application_thread_id(application_id=2) == 720

    # evict_applications validates upfront before mutating and leaves unaffected entries intact.
    with pytest.raises(ValueError, match="positive integer"):
        index.evict_applications(application_ids=[2, 0])
    assert index.lookup_thread(thread_id=720) == (True, t2_recovered)

    # Evict only guild-removed app 2, keeping 7-day resolved app 3 tracked.
    assert index.evict_applications(application_ids=[2, 999]) == 1
    assert index.lookup_thread(thread_id=720) == (True, None)
    assert index.peek_application_thread_id(application_id=2) is None
    assert index.lookup_thread(thread_id=703) == (True, t3)

    # evict_thread marks authoritatively absent; invalidate_thread marks dirty (DB fallback).
    assert index.put_thread(entry=t1) is True
    assert index.invalidate_thread(thread_id=701) is True
    assert index.lookup_thread(thread_id=701) == (False, None)
    assert index.peek_application_thread_id(application_id=1) is None

    assert index.invalidate_server(server_id=200) == 1
    assert index.lookup_thread(thread_id=703) == (False, None)
    assert index.peek_application_thread_id(application_id=3) is None

    # Duplicate thread_id or application_id during load_all raises ValueError.
    with pytest.raises(ValueError, match="Duplicate thread_id"):
        await index.load_all(loader=AsyncMock(return_value=[t1, t1]))
    with pytest.raises(ValueError, match="Duplicate application_id"):
        await index.load_all(
            loader=AsyncMock(
                return_value=[
                    make_thread(thread_id=701, application_id=1),
                    make_thread(thread_id=702, application_id=1),
                ]
            )
        )

    # Lifecycle change invalidates reverse map lookups immediately.
    assert index.put_thread(entry=t3) is True
    lifecycle_id = 2
    assert index.peek_application_thread_id(application_id=3) is None
    assert index.lookup_thread(thread_id=703) == (False, None)
    assert index.clear() is True


async def test_tracked_thread_index_get_or_load_skips_stale_reverse_update():
    index = TrackedThreadIndex()
    t1 = make_thread(thread_id=701, server_id=100, application_id=10, applicant_user_id=200)

    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_load() -> TrackedApplicationThread:
        started.set()
        await release.wait()
        return t1

    load_task = asyncio.create_task(index.get_or_load_thread(thread_id=701, loader=_slow_load))
    await started.wait()
    # Evicting mid-load marks the thread absent and drops the in-flight loader token.
    assert index.evict_thread(thread_id=701) is True
    release.set()
    assert await load_task == t1
    assert index.lookup_thread(thread_id=701) == (True, None)
    assert index.peek_application_thread_id(application_id=10) is None

    # Normal miss on an uncached (or invalidated) thread populates both forward and reverse lookups.
    assert index.invalidate_thread(thread_id=701) is True
    assert await index.get_or_load_thread(thread_id=701, loader=AsyncMock(return_value=t1)) == t1
    assert index.lookup_thread(thread_id=701) == (True, t1)
    assert index.peek_application_thread_id(application_id=10) == 701

    # Mismatched thread_id from loader raises ValueError.
    with pytest.raises(ValueError, match="expected '799'"):
        await index.get_or_load_thread(thread_id=799, loader=AsyncMock(return_value=t1))


async def test_tracked_thread_index_stale_read_does_not_delete_recovered_thread():
    index = TrackedThreadIndex()
    assert await index.load_all(loader=AsyncMock(return_value=[])) == 0
    # Mark thread 701 dirty so get_or_load_thread invokes _stale_loader instead of hitting authoritative None.
    assert index.invalidate_thread(thread_id=701) is True
    old_entry = make_thread(thread_id=701, server_id=100, application_id=10, applicant_user_id=200)
    recovered_entry = make_thread(thread_id=702, server_id=100, application_id=10, applicant_user_id=200)

    started = asyncio.Event()
    release = asyncio.Event()

    async def _stale_loader() -> TrackedApplicationThread:
        started.set()
        await release.wait()
        return old_entry

    read_task = asyncio.create_task(index.get_or_load_thread(thread_id=701, loader=_stale_loader))
    await started.wait()

    # Deleted-thread recovery commits thread 702 while pre-recovery read for 701 is still in flight.
    assert index.put_thread(entry=recovered_entry) is True
    release.set()
    await read_task

    # Live thread 702 must remain intact (never deleted/marked absent) and stale 701 must be invalidated.
    assert index.lookup_thread(thread_id=702) == (True, recovered_entry)
    assert index.peek_thread(thread_id=702) == recovered_entry
    assert index.peek_application_thread_id(application_id=10) == 702
    assert index.lookup_thread(thread_id=701) == (False, None)

    # Pre-existing conflict: when 702 is already cached before a dirty read for 701 returns the same
    # application_id, both entries must be invalidated rather than deleting live thread 702.
    await index.get_or_load_thread(thread_id=701, loader=AsyncMock(return_value=old_entry))
    assert index.lookup_thread(thread_id=701) == (False, None)
    assert index.lookup_thread(thread_id=702) == (False, None)
    assert index.peek_application_thread_id(application_id=10) is None


async def test_tracked_thread_index_inflight_scope_watchers_and_explicit_ids():
    index = TrackedThreadIndex()
    t1 = make_thread(thread_id=701, server_id=100, application_id=1, applicant_user_id=201)
    t2 = make_thread(thread_id=702, server_id=200, application_id=2, applicant_user_id=202)
    t3 = make_thread(thread_id=703, server_id=300, application_id=3, applicant_user_id=203)

    # In-flight load_all must taint entries touched by evict_applications and invalidate_server
    # even when those entries were not yet cached when the mutations ran.
    load_started = asyncio.Event()
    load_release = asyncio.Event()

    async def _slow_load() -> list[TrackedApplicationThread]:
        load_started.set()
        await load_release.wait()
        return [t1, t2, t3]

    load_task = asyncio.create_task(index.load_all(loader=_slow_load))
    await load_started.wait()
    assert index.evict_applications(application_ids=[1], thread_ids=[799]) == 1
    assert index.invalidate_server(server_id=200) == 0
    load_release.set()
    assert await load_task == 3
    assert index.lookup_thread(thread_id=701) == (False, None)
    assert index.lookup_thread(thread_id=702) == (False, None)
    assert index.lookup_thread(thread_id=703) == (True, t3)

    # In-flight get_or_load_thread must invalidate stale rows when evict_application runs mid-load.
    read_started = asyncio.Event()
    read_release = asyncio.Event()

    async def _slow_thread_load() -> TrackedApplicationThread:
        read_started.set()
        await read_release.wait()
        return t1

    read_task = asyncio.create_task(index.get_or_load_thread(thread_id=701, loader=_slow_thread_load))
    await read_started.wait()
    index.evict_application(application_id=1)
    read_release.set()
    await read_task
    assert index.lookup_thread(thread_id=701) == (False, None)

    # Explicit thread_id eviction/invalidation and thread reassignment across applications.
    assert index.evict_application(application_id=1, thread_id=701) is True
    assert index.lookup_thread(thread_id=701) == (True, None)
    assert index.invalidate_application(application_id=1, thread_id=701) is True
    assert index.lookup_thread(thread_id=701) == (False, None)

    t4_reassigned = make_thread(thread_id=703, server_id=300, application_id=4, applicant_user_id=204)
    assert index.put_thread(entry=t4_reassigned) is True
    assert index.peek_application_thread_id(application_id=3) is None
    assert index.peek_application_thread_id(application_id=4) == 703

    # evict_applications validates thread_ids upfront before mutating.
    with pytest.raises(ValueError, match="positive integer"):
        index.evict_applications(application_ids=[4], thread_ids=[0])
    assert index.lookup_thread(thread_id=703) == (True, t4_reassigned)
