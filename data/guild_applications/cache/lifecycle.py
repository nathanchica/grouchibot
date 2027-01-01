"""Coordinated preload and shutdown helpers for guild application caches and lookup indexes."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from data.client import DbLifecycleState
from data.common.retry import run_read
from data.guild_applications import executors
from data.guild_applications.cache.active_applicants import (
    clear_active_applicant_index,
    get_active_applicant_index,
)
from data.guild_applications.cache.config import clear_guild_applications_config_cache
from data.guild_applications.cache.index_common import (
    TrackedApplicationIndexRow,
    TrackedApplicationThread,
    rows_to_tracked_threads,
)
from data.guild_applications.cache.tracked_threads import (
    clear_tracked_thread_index,
    get_tracked_thread_index,
)
from utils.lock import KeyedAsyncLock
from utils.validation import require_non_negative_int

# Per-server in-process lock shared by all lookup-index mutations so DB commits and
# post-commit cache updates execute in the same order without resurrecting evicted rows.
_INDEX_MUTATION_LOCKS: Final[KeyedAsyncLock[int]] = KeyedAsyncLock()


@dataclass(frozen=True, slots=True, kw_only=True)
class GuildApplicationsIndexLoadCounts:
    """Entry counts committed while preloading the tracked thread and active applicant indexes."""

    tracked_threads: int
    indexed_applications: int

    def __post_init__(self) -> None:
        require_non_negative_int(value=self.tracked_threads, name="tracked_threads")
        require_non_negative_int(value=self.indexed_applications, name="indexed_applications")


def _require_consistent_index_rows(
    *,
    rows: Sequence[TrackedApplicationIndexRow],
) -> tuple[TrackedApplicationIndexRow, ...]:
    """Validates unique `application_id` and unique non-null `thread_id` across a shared index snapshot."""
    validated_rows = tuple(rows)
    seen_application_ids: set[int] = set()
    seen_thread_ids: set[int] = set()
    for row in validated_rows:
        if row.application_id in seen_application_ids:
            raise ValueError(f"Duplicate application_id '{row.application_id}' in index snapshot")
        seen_application_ids.add(row.application_id)
        if row.thread_id is not None:
            if row.thread_id in seen_thread_ids:
                raise ValueError(f"Duplicate thread_id '{row.thread_id}' in tracked thread index")
            seen_thread_ids.add(row.thread_id)
    return validated_rows


async def load_guild_applications_indexes(
    *,
    loader: Callable[[], Awaitable[Sequence[TrackedApplicationIndexRow]]] | None = None,
) -> GuildApplicationsIndexLoadCounts:
    """Preloads both the tracked thread index and active applicant index from a single shared query."""
    # Gate the shared fetch on both loader callbacks arriving so both AuthoritativeCache watchers
    # are registered before the DB query runs, regardless of asyncio task scheduling order.
    registered_count = 0
    both_registered = asyncio.Event()
    shared_task: asyncio.Task[tuple[TrackedApplicationIndexRow, ...]] | None = None

    async def _fetch() -> tuple[TrackedApplicationIndexRow, ...]:
        if loader is not None:
            raw_rows = await loader()
        else:

            async def _read(session: AsyncSession) -> tuple[TrackedApplicationIndexRow, ...]:
                return await executors.select_indexed_applications(session=session)

            raw_rows = await run_read(_read, operation_name="guild_applications.load_indexes")
        # Validate once before returning to either index so invalid snapshots never half-load one cache.
        return _require_consistent_index_rows(rows=raw_rows)

    async def _load_shared_rows() -> tuple[TrackedApplicationIndexRow, ...]:
        nonlocal registered_count, shared_task
        registered_count += 1
        if registered_count == 2:
            if shared_task is None:
                shared_task = asyncio.create_task(_fetch())
            both_registered.set()
        else:
            await both_registered.wait()
        if shared_task is None:
            raise RuntimeError("Shared guild applications index load task was cancelled before starting")
        return await asyncio.shield(shared_task)

    async def _load_threads() -> tuple[TrackedApplicationThread, ...]:
        rows = await _load_shared_rows()
        return rows_to_tracked_threads(rows=rows)

    thread_task = asyncio.create_task(get_tracked_thread_index().load_all(loader=_load_threads))
    applicant_task = asyncio.create_task(get_active_applicant_index().load_all(loader=_load_shared_rows))
    try:
        done, pending = await asyncio.wait(
            (thread_task, applicant_task),
            return_when=asyncio.FIRST_EXCEPTION,
        )
        for task in done:
            exc = task.exception()
            if exc is not None:
                both_registered.set()
                for sibling in pending:
                    sibling.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                raise exc
        tracked_count, indexed_count = await asyncio.gather(thread_task, applicant_task)
    finally:
        both_registered.set()
        unfinished_indexes = [task for task in (thread_task, applicant_task) if not task.done()]
        for task in unfinished_indexes:
            task.cancel()
        if unfinished_indexes:
            await asyncio.gather(*unfinished_indexes, return_exceptions=True)
        for task in (thread_task, applicant_task):
            if task.done() and not task.cancelled():
                # Retrieve any stored exception on the sibling task so GC never logs an unretrieved exception.
                task.exception()
        if shared_task is not None:
            if not shared_task.done():
                shared_task.cancel()
                await asyncio.gather(shared_task, return_exceptions=True)
            elif not shared_task.cancelled():
                # Retrieve any stored exception to avoid Python warning about unretrieved task exceptions.
                shared_task.exception()

    return GuildApplicationsIndexLoadCounts(
        tracked_threads=tracked_count,
        indexed_applications=indexed_count,
    )


def get_guild_applications_index_lock() -> KeyedAsyncLock[int]:
    """Returns the process-wide per-server lock serializing lookup-index DB commits and updates."""
    return _INDEX_MUTATION_LOCKS


def clear_guild_applications_caches(*, lifecycle_state: DbLifecycleState | None = None) -> None:
    """Clears all process-wide guild applications caches and lookup indexes."""
    clear_guild_applications_config_cache(lifecycle_state=lifecycle_state)
    clear_tracked_thread_index(lifecycle_state=lifecycle_state)
    clear_active_applicant_index(lifecycle_state=lifecycle_state)
