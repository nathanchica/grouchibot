"""Unit tests for shared guild applications cache lifecycle, value types, and index SQL queries."""

import asyncio
import gc
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from data import client
from data.guild_applications import executors
from data.guild_applications.cache.active_applicants import (
    ActiveApplicantIndex,
    clear_active_applicant_index,
    get_active_applicant_index,
    load_active_applicant_index,
)
from data.guild_applications.cache.config import (
    GuildApplicationsConfigCache,
    clear_guild_applications_config_cache,
    get_guild_applications_config_cache,
    load_guild_applications_config_cache,
)
from data.guild_applications.cache.index_common import (
    TrackedApplicationIndexRow,
    TrackedApplicationThread,
)
from data.guild_applications.cache.lifecycle import (
    GuildApplicationsIndexLoadCounts,
    clear_guild_applications_caches,
    load_guild_applications_indexes,
)
from data.guild_applications.cache.tracked_threads import (
    TrackedThreadIndex,
    clear_tracked_thread_index,
    get_tracked_thread_index,
    load_tracked_thread_index,
)
from data.guild_applications.models import ServerApplicationConfig
from tests.data.guild_applications.cache.helpers import make_config, make_index_row, make_thread
from tests.data.helpers import compile_pg


def test_value_types_validate_bounds():
    thread = make_thread()
    assert thread.thread_id == 700
    assert make_index_row(thread_id=None).thread_id is None
    assert GuildApplicationsIndexLoadCounts(tracked_threads=0, indexed_applications=0).tracked_threads == 0

    for bad_val in (0, -1, True):
        with pytest.raises(ValueError, match="positive integer"):
            TrackedApplicationThread(thread_id=bad_val, server_id=1, application_id=1, applicant_user_id=1)
        with pytest.raises(ValueError, match="positive integer"):
            TrackedApplicationThread(thread_id=1, server_id=bad_val, application_id=1, applicant_user_id=1)
        with pytest.raises(ValueError, match="positive integer"):
            TrackedApplicationThread(thread_id=1, server_id=1, application_id=bad_val, applicant_user_id=1)
        with pytest.raises(ValueError, match="positive integer"):
            TrackedApplicationThread(thread_id=1, server_id=1, application_id=1, applicant_user_id=bad_val)
        with pytest.raises(ValueError, match="positive integer"):
            TrackedApplicationIndexRow(application_id=bad_val, server_id=1, applicant_user_id=1)
        with pytest.raises(ValueError, match="positive integer"):
            TrackedApplicationIndexRow(application_id=1, server_id=1, applicant_user_id=1, thread_id=bad_val)

    for bad_count in (-1, True):
        with pytest.raises(ValueError, match="non-negative integer"):
            GuildApplicationsIndexLoadCounts(tracked_threads=bad_count, indexed_applications=0)
        with pytest.raises(ValueError, match="non-negative integer"):
            GuildApplicationsIndexLoadCounts(tracked_threads=0, indexed_applications=bad_count)


async def test_index_sql_predicates_compile_for_postgresql():
    session = MagicMock()
    execute_result = MagicMock()
    execute_result.all.return_value = []
    execute_result.one_or_none.return_value = None
    session.execute = AsyncMock(return_value=execute_result)

    await executors.select_indexed_applications(session=session, server_id=100, require_thread_id=True)
    idx_sql, idx_params = compile_pg(session.execute.await_args_list[0].args[0])
    assert "guild_applications.status IN" in idx_sql
    assert "guild_applications.thread_id IS NOT NULL" in idx_sql
    assert "guild_applications.thread_delete_after IS NOT NULL" in idx_sql
    assert "guild_applications.thread_deleted_at IS NULL" in idx_sql
    assert "guild_applications.server_id =" in idx_sql
    assert "ORDER BY guild_applications.id ASC" in idx_sql
    assert 100 in idx_params.values()

    await executors.select_tracked_thread(session=session, thread_id=701)
    thread_sql, thread_params = compile_pg(session.execute.await_args_list[1].args[0])
    assert "guild_applications.thread_id =" in thread_sql
    assert "guild_applications.thread_delete_after IS NOT NULL" in thread_sql
    assert "guild_applications.thread_deleted_at IS NULL" in thread_sql
    assert 701 in thread_params.values()


async def test_shared_index_loader_runs_single_query_and_guards_both_indexes():
    rows = [
        make_index_row(application_id=1, server_id=100, applicant_user_id=201, thread_id=701),
        make_index_row(application_id=2, server_id=100, applicant_user_id=201, thread_id=None),
        make_index_row(application_id=3, server_id=200, applicant_user_id=202, thread_id=703),
    ]
    call_count = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def _shared_loader() -> list[TrackedApplicationIndexRow]:
        nonlocal call_count
        call_count += 1
        started.set()
        await release.wait()
        return rows

    load_task = asyncio.create_task(load_guild_applications_indexes(loader=_shared_loader))
    await started.wait()

    # Mutate both indexes while the single shared query is in flight to verify both watchers are registered.
    assert get_tracked_thread_index().put_thread(entry=make_thread(thread_id=701, application_id=1)) is True
    assert get_active_applicant_index().put_server_applicants(server_id=200, rows=()) is True
    release.set()

    counts = await load_task
    assert call_count == 1
    assert counts == GuildApplicationsIndexLoadCounts(tracked_threads=2, indexed_applications=3)
    assert get_tracked_thread_index().lookup_thread(thread_id=701) == (False, None)
    assert get_tracked_thread_index().lookup_thread(thread_id=703) == (
        True,
        make_thread(thread_id=703, server_id=200, application_id=3, applicant_user_id=202),
    )
    assert get_active_applicant_index().lookup_applicant(server_id=100, applicant_user_id=201) == (
        True,
        frozenset({1, 2}),
    )
    assert get_active_applicant_index().lookup_applicant(server_id=200, applicant_user_id=202) == (False, None)


async def test_singleton_load_and_clear_wrappers(monkeypatch: pytest.MonkeyPatch):
    fake_session = MagicMock()

    @asynccontextmanager
    async def _fake_session_ctx() -> AsyncIterator[MagicMock]:
        yield fake_session

    monkeypatch.setattr(client, "get_session", _fake_session_ctx)

    cfg_scalars = MagicMock()
    cfg_scalars.all.return_value = [make_config(server_id=100)]
    fake_session.scalars = AsyncMock(return_value=cfg_scalars)

    exec_result = MagicMock()
    row_obj = MagicMock(id=1, server_id=100, applicant_user_id=201, thread_id=701)
    exec_result.all.return_value = [row_obj]
    fake_session.execute = AsyncMock(return_value=exec_result)

    assert await load_guild_applications_config_cache() == 1
    assert await load_tracked_thread_index() == 1
    assert await load_active_applicant_index() == 1
    assert get_guild_applications_config_cache().is_loaded() is True
    assert get_tracked_thread_index().is_loaded() is True
    assert get_active_applicant_index().is_loaded() is True

    assert clear_guild_applications_config_cache() is True
    assert clear_tracked_thread_index() is True
    assert clear_active_applicant_index() is True
    clear_guild_applications_caches()
    assert get_guild_applications_config_cache().is_loaded() is False
    assert get_tracked_thread_index().is_loaded() is False
    assert get_active_applicant_index().is_loaded() is False


async def test_shared_index_loader_atomic_validation_error_and_cancellation():
    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, object]] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: loop_errors.append(context))
    try:
        # Duplicate thread_id must fail before either index commits (no half-loaded state).
        dup_rows = [
            make_index_row(application_id=1, server_id=100, applicant_user_id=201, thread_id=701),
            make_index_row(application_id=2, server_id=100, applicant_user_id=202, thread_id=701),
        ]
        with pytest.raises(ValueError, match="Duplicate thread_id"):
            await load_guild_applications_indexes(loader=AsyncMock(return_value=dup_rows))
        assert get_tracked_thread_index().is_loaded() is False
        assert get_active_applicant_index().is_loaded() is False

        # Loader errors propagate cleanly across repeated failures without leaving unretrieved task exceptions.
        for _ in range(5):
            with pytest.raises(RuntimeError, match="db boom"):
                await load_guild_applications_indexes(loader=AsyncMock(side_effect=RuntimeError("db boom")))
            assert get_tracked_thread_index().is_loaded() is False
            assert get_active_applicant_index().is_loaded() is False

        gc.collect()
        await asyncio.sleep(0)
        assert loop_errors == []
    finally:
        loop.set_exception_handler(previous_handler)

    # Cancelling the caller cancels the shared fetch task cleanly.
    fetch_started = asyncio.Event()
    fetch_cancelled = asyncio.Event()

    async def _blocking_loader() -> list[TrackedApplicationIndexRow]:
        fetch_started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            fetch_cancelled.set()
            raise
        return []

    task = asyncio.create_task(load_guild_applications_indexes(loader=_blocking_loader))
    await fetch_started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert fetch_cancelled.is_set() is True


async def test_all_caches_discard_load_all_when_cleared_mid_load():
    cfg_cache = GuildApplicationsConfigCache()
    cfg_started, cfg_release = asyncio.Event(), asyncio.Event()

    async def _slow_cfg_loader() -> list[ServerApplicationConfig]:
        cfg_started.set()
        await cfg_release.wait()
        return [make_config(server_id=100)]

    cfg_task = asyncio.create_task(cfg_cache.load_all(loader=_slow_cfg_loader))
    await cfg_started.wait()
    cfg_cache.clear()
    cfg_release.set()
    assert await cfg_task == 0
    assert cfg_cache.is_loaded() is False

    thread_index = TrackedThreadIndex()
    thread_started, thread_release = asyncio.Event(), asyncio.Event()

    async def _slow_thread_loader() -> list[TrackedApplicationThread]:
        thread_started.set()
        await thread_release.wait()
        return [make_thread(thread_id=701)]

    thread_task = asyncio.create_task(thread_index.load_all(loader=_slow_thread_loader))
    await thread_started.wait()
    thread_index.clear()
    thread_release.set()
    assert await thread_task == 0
    assert thread_index.is_loaded() is False

    applicant_index = ActiveApplicantIndex()
    applicant_started, applicant_release = asyncio.Event(), asyncio.Event()

    async def _slow_applicant_loader() -> list[TrackedApplicationIndexRow]:
        applicant_started.set()
        await applicant_release.wait()
        return [make_index_row(application_id=1)]

    applicant_task = asyncio.create_task(applicant_index.load_all(loader=_slow_applicant_loader))
    await applicant_started.wait()
    applicant_index.clear()
    applicant_release.set()
    assert await applicant_task == 0
    assert applicant_index.is_loaded() is False
