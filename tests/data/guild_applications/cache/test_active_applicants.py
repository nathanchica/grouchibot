"""Unit tests for the guild applications active applicant index."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from data.guild_applications.cache.active_applicants import ActiveApplicantIndex
from data.guild_applications.cache.index_common import TrackedApplicationIndexRow
from tests.data.guild_applications.cache.helpers import make_index_row


async def test_active_applicant_index_operations_and_tainting():
    lifecycle_id = 1
    index = ActiveApplicantIndex(lifecycle_state_provider=lambda: (True, lifecycle_id))
    rows = [
        make_index_row(application_id=1, server_id=100, applicant_user_id=201, thread_id=701),
        make_index_row(application_id=2, server_id=100, applicant_user_id=201, thread_id=None),
        make_index_row(application_id=3, server_id=100, applicant_user_id=202, thread_id=703),
        make_index_row(application_id=4, server_id=200, applicant_user_id=203, thread_id=704),
    ]

    assert index.lookup_applicant(server_id=100, applicant_user_id=201) == (False, None)
    assert index.peek_applicant_application_ids(server_id=100, applicant_user_id=201) is None
    assert index.peek_server_applicants(server_id=100) is None
    assert index.add_application(server_id=100, applicant_user_id=201, application_id=1) is False

    # Concurrent mutation during load_all taints only the touched server.
    load_started = asyncio.Event()
    load_release = asyncio.Event()

    async def _slow_load() -> list[TrackedApplicationIndexRow]:
        load_started.set()
        await load_release.wait()
        return rows

    load_task = asyncio.create_task(index.load_all(loader=_slow_load))
    await load_started.wait()
    assert index.put_server_applicants(server_id=200, rows=()) is True
    load_release.set()
    assert await load_task == 4
    assert index.is_loaded() is True
    assert index.lookup_applicant(server_id=200, applicant_user_id=203) == (False, None)
    assert index.lookup_applicant(server_id=100, applicant_user_id=201) == (True, frozenset({1, 2}))
    assert index.lookup_applicant(server_id=999, applicant_user_id=1) == (True, frozenset())

    # Adding an already-present application ID still returns True when server is cached.
    assert index.add_application(server_id=100, applicant_user_id=201, application_id=1) is True
    assert index.add_application(server_id=100, applicant_user_id=201, application_id=99) is True
    assert index.lookup_applicant(server_id=100, applicant_user_id=201) == (True, frozenset({1, 2, 99}))

    # remove_applications preserves unaffected 7-day resolved IDs for the same user and other users.
    with pytest.raises(ValueError, match="positive integer"):
        index.remove_applications(server_id=100, application_ids=[1, -5])
    assert index.lookup_applicant(server_id=100, applicant_user_id=201) == (True, frozenset({1, 2, 99}))

    assert index.remove_applications(server_id=100, application_ids=[1, 99]) == 2
    assert index.lookup_applicant(server_id=100, applicant_user_id=201) == (True, frozenset({2}))
    assert index.lookup_applicant(server_id=100, applicant_user_id=202) == (True, frozenset({3}))

    assert index.remove_application(server_id=100, applicant_user_id=201, application_id=999) is False
    assert index.remove_application(server_id=100, applicant_user_id=201, application_id=2) is True
    assert index.lookup_applicant(server_id=100, applicant_user_id=201) == (True, frozenset())
    assert index.peek_server_applicants(server_id=100) == {202: frozenset({3})}

    # Validation checks on put_server_applicants and load_all.
    with pytest.raises(ValueError, match="expected '100'"):
        index.put_server_applicants(server_id=100, rows=[make_index_row(server_id=999)])
    with pytest.raises(ValueError, match="Duplicate application_id"):
        await index.load_all(
            loader=AsyncMock(
                return_value=[
                    make_index_row(application_id=1, server_id=100),
                    make_index_row(application_id=1, server_id=200),
                ]
            )
        )

    # Fallback loader populates server and applicant queries on miss.
    server_loader = AsyncMock(return_value=[make_index_row(application_id=4, server_id=200, applicant_user_id=203)])
    assert await index.get_or_load_server_applicants(server_id=200, loader=server_loader) == {203: frozenset({4})}
    assert await index.get_or_load_applicant(server_id=200, applicant_user_id=203, loader=server_loader) == frozenset(
        {4}
    )
    assert server_loader.await_count == 1

    lifecycle_id = 2
    assert index.is_loaded() is False
    assert index.invalidate_server(server_id=100, lifecycle_state=(True, 1)) is False
    assert index.clear() is True


async def test_active_applicant_index_singleflight_and_concurrent_mutations():
    index = ActiveApplicantIndex()
    loaded_rows = [make_index_row(application_id=1, server_id=100, applicant_user_id=201)]

    # Single-flight coalescing shares one DB read across concurrent misses for the same server.
    miss_started = asyncio.Event()
    miss_release = asyncio.Event()
    load_calls = 0

    async def _slow_server_load() -> list[TrackedApplicationIndexRow]:
        nonlocal load_calls
        load_calls += 1
        miss_started.set()
        await miss_release.wait()
        return loaded_rows

    task_a = asyncio.create_task(index.get_or_load_server_applicants(server_id=100, loader=_slow_server_load))
    await miss_started.wait()
    task_b = asyncio.create_task(
        index.get_or_load_applicant(server_id=100, applicant_user_id=201, loader=_slow_server_load)
    )
    await asyncio.sleep(0)
    miss_release.set()
    server_map, user_apps = await asyncio.gather(task_a, task_b)
    assert load_calls == 1
    assert server_map == {201: frozenset({1})}
    assert user_apps == frozenset({1})

    # Concurrent mutations during an in-flight load prevent the stale read from committing.
    assert await index.load_all(loader=AsyncMock(return_value=[])) == 0
    assert index.invalidate_server(server_id=100) is True
    for mutation_kind in ("add", "remove", "remove_many"):
        read_started = asyncio.Event()
        read_release = asyncio.Event()

        async def _stale_read(
            *,
            started: asyncio.Event = read_started,
            release: asyncio.Event = read_release,
        ) -> list[TrackedApplicationIndexRow]:
            started.set()
            await release.wait()
            return loaded_rows

        if mutation_kind == "add":
            read_task = asyncio.create_task(
                index.get_or_load_applicant(server_id=100, applicant_user_id=201, loader=_stale_read)
            )
            await read_started.wait()
            assert index.add_application(server_id=100, applicant_user_id=201, application_id=2) is False
        elif mutation_kind == "remove":
            read_task = asyncio.create_task(index.get_or_load_server_applicants(server_id=100, loader=_stale_read))
            await read_started.wait()
            assert index.remove_application(server_id=100, applicant_user_id=201, application_id=1) is False
        else:
            read_task = asyncio.create_task(index.get_or_load_server_applicants(server_id=100, loader=_stale_read))
            await read_started.wait()
            assert index.remove_applications(server_id=100, application_ids=[1]) == 0

        read_release.set()
        await read_task
        # The server must remain dirty so the next lookup reloads fresh state from PostgreSQL.
        assert index.lookup_applicant(server_id=100, applicant_user_id=201) == (False, None)


async def test_active_applicant_index_dirty_server_stays_dirty_on_mutations():
    index = ActiveApplicantIndex()
    assert (
        await index.load_all(
            loader=AsyncMock(return_value=[make_index_row(application_id=1, server_id=100, applicant_user_id=201)])
        )
        == 1
    )
    assert index.invalidate_server(server_id=100) is True
    assert index.lookup_applicant(server_id=100, applicant_user_id=201) == (False, None)

    assert index.add_application(server_id=100, applicant_user_id=201, application_id=2) is False
    assert index.remove_application(server_id=100, applicant_user_id=201, application_id=1) is False
    assert index.remove_applications(server_id=100, application_ids=[1]) == 0
    assert index.lookup_applicant(server_id=100, applicant_user_id=201) == (False, None)

    reload_loader = AsyncMock(return_value=[make_index_row(application_id=9, server_id=100, applicant_user_id=201)])
    assert await index.get_or_load_applicant(server_id=100, applicant_user_id=201, loader=reload_loader) == frozenset(
        {9}
    )
    assert reload_loader.await_count == 1


async def test_active_applicant_index_remove_applications_empty_and_sparse_eviction():
    index = ActiveApplicantIndex()
    assert (
        await index.load_all(
            loader=AsyncMock(
                return_value=[
                    make_index_row(application_id=1, server_id=100, applicant_user_id=201),
                    make_index_row(application_id=2, server_id=100, applicant_user_id=202),
                ]
            )
        )
        == 2
    )
    assert index.remove_applications(server_id=100, application_ids=()) == 0
    assert index.peek_server_applicants(server_id=100) == {201: frozenset({1}), 202: frozenset({2})}

    # Removing the last remaining applications evicts the server entry instead of storing an empty map.
    assert index.remove_applications(server_id=100, application_ids=[1, 2]) == 2
    assert index.lookup_applicant(server_id=100, applicant_user_id=201) == (True, frozenset())
    assert index.peek_server_applicants(server_id=100) == {}
    assert 100 not in index._cache._entries


def test_active_applicant_index_validation_rejects_duplicates_and_invalid_ids():
    index = ActiveApplicantIndex()

    with pytest.raises(ValueError, match="Duplicate application_id"):
        index.put_server_applicants(
            server_id=100,
            rows=[
                make_index_row(application_id=1, server_id=100, applicant_user_id=201),
                make_index_row(application_id=1, server_id=100, applicant_user_id=202),
            ],
        )

    for invalid_id in (0, -1, True):
        with pytest.raises(ValueError, match="server_id"):
            index.lookup_applicant(server_id=invalid_id, applicant_user_id=201)
        with pytest.raises(ValueError, match="applicant_user_id"):
            index.lookup_applicant(server_id=100, applicant_user_id=invalid_id)
        with pytest.raises(ValueError, match="server_id"):
            index.peek_server_applicants(server_id=invalid_id)
        with pytest.raises(ValueError, match="application_id"):
            index.add_application(server_id=100, applicant_user_id=201, application_id=invalid_id)
        with pytest.raises(ValueError, match="application_id"):
            index.remove_application(server_id=100, applicant_user_id=201, application_id=invalid_id)
        with pytest.raises(ValueError, match="application_id"):
            index.remove_applications(server_id=100, application_ids=[invalid_id])
        with pytest.raises(ValueError, match="server_id"):
            index.invalidate_server(server_id=invalid_id)
