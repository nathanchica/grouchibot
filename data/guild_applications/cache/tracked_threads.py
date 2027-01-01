"""Startup-preloaded authoritative reverse lookup index mapping Discord thread IDs to applications."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Sequence
from typing import Final, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from data import client
from data.client import DbLifecycleState
from data.common.cache import AuthoritativeCache
from data.common.retry import run_read
from data.guild_applications import executors
from data.guild_applications.cache.index_common import (
    TrackedApplicationIndexRow,
    TrackedApplicationThread,
    rows_to_tracked_threads,
)
from utils.validation import require_positive_int


def _build_tracked_thread_map(
    *,
    entries: Sequence[TrackedApplicationThread],
) -> dict[int, TrackedApplicationThread]:
    thread_map: dict[int, TrackedApplicationThread] = {}
    seen_application_ids: set[int] = set()
    for entry in entries:
        if entry.thread_id in thread_map:
            raise ValueError(f"Duplicate thread_id '{entry.thread_id}' in tracked thread index")
        if entry.application_id in seen_application_ids:
            raise ValueError(f"Duplicate application_id '{entry.application_id}' in tracked thread index")
        thread_map[entry.thread_id] = entry
        seen_application_ids.add(entry.application_id)
    return thread_map


class TrackedThreadIndex:
    """Authoritative `thread_id -> TrackedApplicationThread` index for zero-DB thread delete filtering."""

    def __init__(
        self,
        *,
        lifecycle_state_provider: Callable[[], DbLifecycleState] | None = None,
    ) -> None:
        self._lifecycle_state_provider = lifecycle_state_provider
        self._cache: AuthoritativeCache[int, TrackedApplicationThread | None] = AuthoritativeCache(
            default_factory=lambda _thread_id: None,
            is_default=lambda entry: entry is None,
            lifecycle_state_provider=lifecycle_state_provider,
        )
        # Reverse index supports eviction/invalidation by application_id without scanning all threads.
        self._thread_id_by_application: dict[int, int] = {}
        self._reverse_lifecycle_state: DbLifecycleState | None = None
        # Watchers track application_id and server_id mutations overlapping in-flight load_all / get_or_load_thread
        # calls so stale DB reads cannot commit entries evicted or replaced while awaiting PostgreSQL.
        self._inflight_scope_watchers: dict[object, tuple[DbLifecycleState, set[int], set[int]]] = {}

    def _current_lifecycle_state(self) -> DbLifecycleState:
        if self._lifecycle_state_provider is not None:
            return self._lifecycle_state_provider()
        return client.get_db_lifecycle_state()

    def _matching_lifecycle_state(
        self,
        *,
        lifecycle_state: DbLifecycleState | None,
    ) -> DbLifecycleState | None:
        active_lifecycle_state = self._current_lifecycle_state()
        if lifecycle_state is not None and active_lifecycle_state != lifecycle_state:
            return None
        return active_lifecycle_state

    def _sync_reverse_map_for_lifecycle_state(self, *, active_lifecycle_state: DbLifecycleState) -> None:
        if self._reverse_lifecycle_state != active_lifecycle_state:
            self._thread_id_by_application.clear()
            self._reverse_lifecycle_state = active_lifecycle_state

    def _rebuild_reverse_map(self, *, active_lifecycle_state: DbLifecycleState) -> None:
        rebuilt: dict[int, int] = {}
        for thread_id, entry in self._cache.peek_active_entries(lifecycle_state=active_lifecycle_state):
            if entry is not None:
                rebuilt[entry.application_id] = thread_id
        self._thread_id_by_application = rebuilt
        self._reverse_lifecycle_state = active_lifecycle_state

    def _drop_reverse_mapping_for_thread(
        self,
        *,
        thread_id: int,
        existing_entry: TrackedApplicationThread | None,
    ) -> None:
        if existing_entry is None:
            return
        if self._thread_id_by_application.get(existing_entry.application_id) == thread_id:
            self._thread_id_by_application.pop(existing_entry.application_id, None)

    def _record_app_mutations(
        self,
        *,
        lifecycle_state: DbLifecycleState,
        application_ids: Collection[int],
    ) -> None:
        if not application_ids or not self._inflight_scope_watchers:
            return
        for watcher_lifecycle_state, touched_app_ids, _touched_server_ids in self._inflight_scope_watchers.values():
            if watcher_lifecycle_state == lifecycle_state:
                touched_app_ids.update(application_ids)

    def _record_server_mutation(
        self,
        *,
        lifecycle_state: DbLifecycleState,
        server_id: int,
    ) -> None:
        for watcher_lifecycle_state, _touched_app_ids, touched_server_ids in self._inflight_scope_watchers.values():
            if watcher_lifecycle_state == lifecycle_state:
                touched_server_ids.add(server_id)

    async def _load_all_from_db(self) -> tuple[TrackedApplicationThread, ...]:
        async def _read(session: AsyncSession) -> tuple[TrackedApplicationIndexRow, ...]:
            return await executors.select_indexed_applications(session=session, require_thread_id=True)

        rows = await run_read(_read, operation_name="guild_applications.load_all_tracked_threads")
        return rows_to_tracked_threads(rows=rows)

    async def _load_thread_from_db(self, *, thread_id: int) -> TrackedApplicationThread | None:
        async def _read(session: AsyncSession) -> TrackedApplicationThread | None:
            return await executors.select_tracked_thread(session=session, thread_id=thread_id)

        return await run_read(_read, operation_name="guild_applications.load_tracked_thread")

    def is_loaded(self) -> bool:
        """Returns True when the startup snapshot is loaded for the active DB lifecycle state."""
        return self._cache.is_loaded()

    def lookup_thread(
        self,
        *,
        thread_id: int,
    ) -> tuple[Literal[True], TrackedApplicationThread | None] | tuple[Literal[False], None]:
        """Synchronously returns `(True, entry_or_none)` on hit, or `(False, None)` on miss."""
        validated_thread_id = require_positive_int(value=thread_id, name="thread_id")
        return self._cache.peek(validated_thread_id)

    def peek_thread(self, *, thread_id: int) -> TrackedApplicationThread | None:
        """Synchronously returns the tracked thread entry for `thread_id`, or `None`."""
        _, entry = self.lookup_thread(thread_id=thread_id)
        return entry

    def peek_application_thread_id(self, *, application_id: int) -> int | None:
        """Synchronously returns the cached `thread_id` mapped to `application_id`, or `None`."""
        validated_app_id = require_positive_int(value=application_id, name="application_id")
        active_lifecycle_state = self._current_lifecycle_state()
        if self._reverse_lifecycle_state != active_lifecycle_state:
            return None
        thread_id = self._thread_id_by_application.get(validated_app_id)
        if thread_id is None:
            return None
        peek = self._cache.peek(thread_id)
        if peek[0] is True and peek[1] is not None and peek[1].application_id == validated_app_id:
            return thread_id
        self._thread_id_by_application.pop(validated_app_id, None)
        return None

    def put_thread(
        self,
        *,
        entry: TrackedApplicationThread,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> bool:
        """Stores `entry`, marking any superseded `thread_id` for the same application authoritatively absent."""
        active_lifecycle_state = self._matching_lifecycle_state(lifecycle_state=lifecycle_state)
        if active_lifecycle_state is None:
            return False

        self._sync_reverse_map_for_lifecycle_state(active_lifecycle_state=active_lifecycle_state)
        self._record_app_mutations(
            lifecycle_state=active_lifecycle_state,
            application_ids=(entry.application_id,),
        )
        # If the application moved to a new thread (e.g., deleted-thread recovery), mark the old thread absent.
        old_thread_id = self._thread_id_by_application.get(entry.application_id)
        if old_thread_id is not None and old_thread_id != entry.thread_id:
            self._cache.delete(old_thread_id, lifecycle_state=active_lifecycle_state)

        existing = self._cache.peek(entry.thread_id)
        if existing[0] is True and existing[1] is not None and existing[1].application_id != entry.application_id:
            self._drop_reverse_mapping_for_thread(thread_id=entry.thread_id, existing_entry=existing[1])

        stored = self._cache.set(entry.thread_id, value=entry, lifecycle_state=active_lifecycle_state)
        if stored:
            self._thread_id_by_application[entry.application_id] = entry.thread_id
        return stored

    def evict_thread(
        self,
        *,
        thread_id: int,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> bool:
        """Marks `thread_id` authoritatively absent to suppress redundant `on_thread_delete` DB wakeups."""
        validated_thread_id = require_positive_int(value=thread_id, name="thread_id")
        active_lifecycle_state = self._matching_lifecycle_state(lifecycle_state=lifecycle_state)
        if active_lifecycle_state is None:
            return False

        self._sync_reverse_map_for_lifecycle_state(active_lifecycle_state=active_lifecycle_state)
        existing = self._cache.peek(validated_thread_id)
        existing_entry = existing[1] if existing[0] is True else None
        evicted = self._cache.delete(validated_thread_id, lifecycle_state=active_lifecycle_state)
        if evicted:
            self._drop_reverse_mapping_for_thread(thread_id=validated_thread_id, existing_entry=existing_entry)
        return evicted

    def evict_application(
        self,
        *,
        application_id: int,
        thread_id: int | None = None,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> bool:
        """Evicts the tracked thread(s) associated with `application_id` as authoritatively absent."""
        validated_app_id = require_positive_int(value=application_id, name="application_id")
        validated_thread_id = require_positive_int(value=thread_id, name="thread_id") if thread_id is not None else None
        active_lifecycle_state = self._matching_lifecycle_state(lifecycle_state=lifecycle_state)
        if active_lifecycle_state is None:
            return False

        self._sync_reverse_map_for_lifecycle_state(active_lifecycle_state=active_lifecycle_state)
        self._record_app_mutations(
            lifecycle_state=active_lifecycle_state,
            application_ids=(validated_app_id,),
        )
        mapped_thread_id = self._thread_id_by_application.pop(validated_app_id, None)
        evicted_any = False
        if mapped_thread_id is not None:
            evicted_any = (
                self.evict_thread(thread_id=mapped_thread_id, lifecycle_state=active_lifecycle_state) or evicted_any
            )
        if validated_thread_id is not None and validated_thread_id != mapped_thread_id:
            evicted_any = (
                self.evict_thread(thread_id=validated_thread_id, lifecycle_state=active_lifecycle_state) or evicted_any
            )
        return evicted_any

    def evict_applications(
        self,
        *,
        application_ids: Collection[int],
        thread_ids: Collection[int] = (),
        lifecycle_state: DbLifecycleState | None = None,
    ) -> int:
        """Evicts tracked threads for `application_ids` and explicit `thread_ids`, validating all IDs upfront."""
        # Validate every ID before mutating so a bad argument never leaves partial eviction state.
        target_app_ids = list(
            dict.fromkeys(require_positive_int(value=app_id, name="application_id") for app_id in application_ids)
        )
        target_thread_ids = list(
            dict.fromkeys(require_positive_int(value=thread_id, name="thread_id") for thread_id in thread_ids)
        )
        if not target_app_ids and not target_thread_ids:
            return 0
        active_lifecycle_state = self._matching_lifecycle_state(lifecycle_state=lifecycle_state)
        if active_lifecycle_state is None:
            return 0

        self._sync_reverse_map_for_lifecycle_state(active_lifecycle_state=active_lifecycle_state)
        self._record_app_mutations(
            lifecycle_state=active_lifecycle_state,
            application_ids=target_app_ids,
        )
        threads_to_evict: list[int] = []
        seen_threads: set[int] = set()
        for app_id in target_app_ids:
            mapped_thread_id = self._thread_id_by_application.pop(app_id, None)
            if mapped_thread_id is not None and mapped_thread_id not in seen_threads:
                seen_threads.add(mapped_thread_id)
                threads_to_evict.append(mapped_thread_id)
        for explicit_thread_id in target_thread_ids:
            if explicit_thread_id not in seen_threads:
                seen_threads.add(explicit_thread_id)
                threads_to_evict.append(explicit_thread_id)

        evicted_count = 0
        for thread_id in threads_to_evict:
            if self.evict_thread(thread_id=thread_id, lifecycle_state=active_lifecycle_state):
                evicted_count += 1
        return evicted_count

    def invalidate_thread(
        self,
        *,
        thread_id: int,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> bool:
        """Marks `thread_id` dirty (or drops fallback entry) so the next lookup falls back to PostgreSQL."""
        validated_thread_id = require_positive_int(value=thread_id, name="thread_id")
        active_lifecycle_state = self._matching_lifecycle_state(lifecycle_state=lifecycle_state)
        if active_lifecycle_state is None:
            return False

        self._sync_reverse_map_for_lifecycle_state(active_lifecycle_state=active_lifecycle_state)
        existing = self._cache.peek(validated_thread_id)
        existing_entry = existing[1] if existing[0] is True else None
        invalidated = self._cache.invalidate(validated_thread_id, lifecycle_state=active_lifecycle_state)
        if invalidated:
            self._drop_reverse_mapping_for_thread(thread_id=validated_thread_id, existing_entry=existing_entry)
        return invalidated

    def invalidate_application(
        self,
        *,
        application_id: int,
        thread_id: int | None = None,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> bool:
        """Invalidates tracked thread entries associated with `application_id` so lookups reload from DB."""
        validated_app_id = require_positive_int(value=application_id, name="application_id")
        validated_thread_id = require_positive_int(value=thread_id, name="thread_id") if thread_id is not None else None
        active_lifecycle_state = self._matching_lifecycle_state(lifecycle_state=lifecycle_state)
        if active_lifecycle_state is None:
            return False

        self._sync_reverse_map_for_lifecycle_state(active_lifecycle_state=active_lifecycle_state)
        self._record_app_mutations(
            lifecycle_state=active_lifecycle_state,
            application_ids=(validated_app_id,),
        )
        mapped_thread_id = self._thread_id_by_application.pop(validated_app_id, None)
        invalidated_any = False
        if mapped_thread_id is not None:
            invalidated_any = (
                self.invalidate_thread(thread_id=mapped_thread_id, lifecycle_state=active_lifecycle_state)
                or invalidated_any
            )
        if validated_thread_id is not None and validated_thread_id != mapped_thread_id:
            invalidated_any = (
                self.invalidate_thread(thread_id=validated_thread_id, lifecycle_state=active_lifecycle_state)
                or invalidated_any
            )
        return invalidated_any

    def invalidate_server(
        self,
        *,
        server_id: int,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> int:
        """Invalidates every currently cached thread entry belonging to `server_id`."""
        validated_server_id = require_positive_int(value=server_id, name="server_id")
        active_lifecycle_state = self._matching_lifecycle_state(lifecycle_state=lifecycle_state)
        if active_lifecycle_state is None:
            return 0

        self._sync_reverse_map_for_lifecycle_state(active_lifecycle_state=active_lifecycle_state)
        self._record_server_mutation(lifecycle_state=active_lifecycle_state, server_id=validated_server_id)
        matching_thread_ids = [
            thread_id
            for thread_id, entry in self._cache.peek_active_entries(lifecycle_state=active_lifecycle_state)
            if entry is not None and entry.server_id == validated_server_id
        ]
        invalidated_count = 0
        for thread_id in matching_thread_ids:
            if self.invalidate_thread(thread_id=thread_id, lifecycle_state=active_lifecycle_state):
                invalidated_count += 1
        return invalidated_count

    def clear(self, *, lifecycle_state: DbLifecycleState | None = None) -> bool:
        """Clears all authoritative, fallback, and reverse-index thread entries."""
        cleared = self._cache.clear(lifecycle_state=lifecycle_state)
        if cleared:
            self._thread_id_by_application.clear()
            self._reverse_lifecycle_state = None
        return cleared

    async def load_all(
        self,
        *,
        loader: Callable[[], Awaitable[Sequence[TrackedApplicationThread]]] | None = None,
    ) -> int:
        """Loads all tracked application threads into the authoritative cache and rebuilds reverse lookups."""
        effective_loader = loader if loader is not None else self._load_all_from_db
        loaded_count = 0
        load_lifecycle_state = self._current_lifecycle_state()
        touched_app_ids: set[int] = set()
        touched_server_ids: set[int] = set()
        watcher_key = object()
        self._inflight_scope_watchers[watcher_key] = (load_lifecycle_state, touched_app_ids, touched_server_ids)

        async def _load() -> dict[int, TrackedApplicationThread | None]:
            nonlocal loaded_count
            entries = await effective_loader()
            thread_map = _build_tracked_thread_map(entries=entries)
            loaded_count = len(thread_map)
            return dict(thread_map)

        try:
            committed = await self._cache.load_all(loader=_load)
            if not committed:
                return 0
            # Invalidate any entry whose application_id or server_id was evicted/replaced while load_all awaited DB.
            if touched_app_ids or touched_server_ids:
                for thread_id, entry in self._cache.peek_active_entries(lifecycle_state=load_lifecycle_state):
                    if entry is not None and (
                        entry.application_id in touched_app_ids or entry.server_id in touched_server_ids
                    ):
                        self._cache.invalidate(thread_id, lifecycle_state=load_lifecycle_state)
            # Rebuild from the committed cache view so threads tainted by concurrent mutations stay excluded.
            self._rebuild_reverse_map(active_lifecycle_state=load_lifecycle_state)
            return loaded_count
        finally:
            self._inflight_scope_watchers.pop(watcher_key, None)

    async def get_or_load_thread(
        self,
        *,
        thread_id: int,
        loader: Callable[[], Awaitable[TrackedApplicationThread | None]] | None = None,
    ) -> TrackedApplicationThread | None:
        """Returns the cached `TrackedApplicationThread` for `thread_id`, loading from DB on miss."""
        validated_thread_id = require_positive_int(value=thread_id, name="thread_id")
        effective_loader = (
            loader if loader is not None else (lambda: self._load_thread_from_db(thread_id=validated_thread_id))
        )
        did_load = False
        load_lifecycle_state: DbLifecycleState | None = None
        touched_app_ids: set[int] = set()
        touched_server_ids: set[int] = set()
        watcher_key: object | None = None

        async def _load() -> TrackedApplicationThread | None:
            nonlocal did_load, load_lifecycle_state, watcher_key
            did_load = True
            load_lifecycle_state = self._current_lifecycle_state()
            watcher_key = object()
            self._inflight_scope_watchers[watcher_key] = (load_lifecycle_state, touched_app_ids, touched_server_ids)
            loaded = await effective_loader()
            if loaded is not None and loaded.thread_id != validated_thread_id:
                raise ValueError(
                    f"Loaded thread entry has thread_id '{loaded.thread_id}', expected '{validated_thread_id}'"
                )
            return loaded

        try:
            resolved = await self._cache.get_or_load(validated_thread_id, loader=_load)
            if not did_load or resolved is None or load_lifecycle_state is None:
                return resolved

            # If a concurrent app/server mutation ran during the DB read and the cached entry matches the
            # loaded value, conservatively invalidate it (including if a concurrent put_thread happened to
            # write an equal entry) rather than letting a stale pre-mutation row survive.
            if self._current_lifecycle_state() != load_lifecycle_state:
                return resolved
            peek = self._cache.peek(validated_thread_id)
            if peek[0] is not True or peek[1] != resolved:
                return resolved
            if resolved.application_id in touched_app_ids or resolved.server_id in touched_server_ids:
                self._cache.invalidate(validated_thread_id, lifecycle_state=load_lifecycle_state)
                self._drop_reverse_mapping_for_thread(thread_id=validated_thread_id, existing_entry=resolved)
                return resolved

            self._sync_reverse_map_for_lifecycle_state(active_lifecycle_state=load_lifecycle_state)
            old_thread_id = self._thread_id_by_application.get(resolved.application_id)
            if old_thread_id is not None and old_thread_id != validated_thread_id:
                # Never delete a live cached thread from a read path; invalidate both entries so the next
                # lookup reloads authoritative state from PostgreSQL.
                self._cache.invalidate(old_thread_id, lifecycle_state=load_lifecycle_state)
                self._cache.invalidate(validated_thread_id, lifecycle_state=load_lifecycle_state)
                self._thread_id_by_application.pop(resolved.application_id, None)
                return resolved
            self._thread_id_by_application[resolved.application_id] = validated_thread_id
            return resolved
        finally:
            if watcher_key is not None:
                self._inflight_scope_watchers.pop(watcher_key, None)


_default_tracked_thread_index: Final[TrackedThreadIndex] = TrackedThreadIndex()


def get_tracked_thread_index() -> TrackedThreadIndex:
    """Returns the process-wide default `TrackedThreadIndex` instance."""
    return _default_tracked_thread_index


async def load_tracked_thread_index() -> int:
    """Preloads all tracked application threads into the process-wide default index."""
    return await _default_tracked_thread_index.load_all()


def clear_tracked_thread_index(*, lifecycle_state: DbLifecycleState | None = None) -> bool:
    """Clears the process-wide default `TrackedThreadIndex` instance."""
    return _default_tracked_thread_index.clear(lifecycle_state=lifecycle_state)
