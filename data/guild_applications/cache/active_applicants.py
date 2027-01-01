"""Startup-preloaded authoritative active applicant lookup index for guild applications."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from types import MappingProxyType
from typing import Final, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from data.client import DbLifecycleState
from data.common.cache import AuthoritativeCache
from data.common.retry import run_read
from data.guild_applications import executors
from data.guild_applications.cache.index_common import (
    TrackedApplicationIndexRow,
)
from utils.validation import require_positive_int

_EMPTY_APPLICATION_IDS: Final[frozenset[int]] = frozenset()
_EMPTY_SERVER_APPLICANTS: Final[Mapping[int, frozenset[int]]] = MappingProxyType({})


def _build_server_applicants_map(
    *,
    server_id: int,
    rows: Sequence[TrackedApplicationIndexRow],
) -> Mapping[int, frozenset[int]]:
    require_positive_int(value=server_id, name="server_id")
    if not rows:
        return _EMPTY_SERVER_APPLICANTS

    grouped: dict[int, set[int]] = {}
    seen_application_ids: set[int] = set()
    for row in rows:
        if row.server_id != server_id:
            raise ValueError(
                f"Application '{row.application_id}' belongs to server '{row.server_id}', expected '{server_id}'"
            )
        if row.application_id in seen_application_ids:
            raise ValueError(f"Duplicate application_id '{row.application_id}' for server '{server_id}'")
        seen_application_ids.add(row.application_id)
        grouped.setdefault(row.applicant_user_id, set()).add(row.application_id)

    return MappingProxyType({user_id: frozenset(app_ids) for user_id, app_ids in grouped.items()})


class ActiveApplicantIndex:
    """Authoritative `(server_id, applicant_user_id) -> frozenset[application_id]` index for leave fast paths."""

    def __init__(
        self,
        *,
        lifecycle_state_provider: Callable[[], DbLifecycleState] | None = None,
    ) -> None:
        self._cache: AuthoritativeCache[int, Mapping[int, frozenset[int]]] = AuthoritativeCache(
            default_factory=lambda _server_id: _EMPTY_SERVER_APPLICANTS,
            is_default=lambda applicant_map: not applicant_map,
            lifecycle_state_provider=lifecycle_state_provider,
        )

    async def _load_all_from_db(self) -> tuple[TrackedApplicationIndexRow, ...]:
        async def _read(session: AsyncSession) -> tuple[TrackedApplicationIndexRow, ...]:
            return await executors.select_indexed_applications(session=session)

        return await run_read(_read, operation_name="guild_applications.load_all_active_applicants")

    async def _load_server_from_db(self, *, server_id: int) -> tuple[TrackedApplicationIndexRow, ...]:
        async def _read(session: AsyncSession) -> tuple[TrackedApplicationIndexRow, ...]:
            return await executors.select_indexed_applications(session=session, server_id=server_id)

        return await run_read(_read, operation_name="guild_applications.load_server_active_applicants")

    async def _get_or_load_server_mapping(
        self,
        *,
        server_id: int,
        loader: Callable[[], Awaitable[Sequence[TrackedApplicationIndexRow]]] | None = None,
    ) -> Mapping[int, frozenset[int]]:
        validated_server_id = require_positive_int(value=server_id, name="server_id")
        effective_loader = (
            loader if loader is not None else (lambda: self._load_server_from_db(server_id=validated_server_id))
        )

        async def _load() -> Mapping[int, frozenset[int]]:
            rows = await effective_loader()
            return _build_server_applicants_map(server_id=validated_server_id, rows=rows)

        return await self._cache.get_or_load(validated_server_id, loader=_load)

    def is_loaded(self) -> bool:
        """Returns True when the startup snapshot is loaded for the active DB lifecycle state."""
        return self._cache.is_loaded()

    def lookup_applicant(
        self,
        *,
        server_id: int,
        applicant_user_id: int,
    ) -> tuple[Literal[True], frozenset[int]] | tuple[Literal[False], None]:
        """Synchronously returns `(True, application_ids)` on server hit, or `(False, None)` on miss."""
        validated_server_id = require_positive_int(value=server_id, name="server_id")
        validated_user_id = require_positive_int(value=applicant_user_id, name="applicant_user_id")
        peek = self._cache.peek(validated_server_id)
        if peek[0] is False:
            return False, None
        return True, peek[1].get(validated_user_id, _EMPTY_APPLICATION_IDS)

    def peek_applicant_application_ids(
        self,
        *,
        server_id: int,
        applicant_user_id: int,
    ) -> frozenset[int] | None:
        """Synchronously returns cached application IDs for `(server_id, applicant_user_id)`, or `None` on miss."""
        found, app_ids = self.lookup_applicant(server_id=server_id, applicant_user_id=applicant_user_id)
        return app_ids if found else None

    def peek_server_applicants(self, *, server_id: int) -> dict[int, frozenset[int]] | None:
        """Synchronously returns a copy of `{applicant_user_id: frozenset[app_id]}` for `server_id`, or `None`."""
        validated_server_id = require_positive_int(value=server_id, name="server_id")
        peek = self._cache.peek(validated_server_id)
        if peek[0] is False:
            return None
        return dict(peek[1])

    def add_application(
        self,
        *,
        server_id: int,
        applicant_user_id: int,
        application_id: int,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> bool:
        """Adds `application_id` for `(server_id, applicant_user_id)` when `server_id` is cached or authoritative."""
        validated_server_id = require_positive_int(value=server_id, name="server_id")
        validated_user_id = require_positive_int(value=applicant_user_id, name="applicant_user_id")
        validated_app_id = require_positive_int(value=application_id, name="application_id")

        def _apply(current: Mapping[int, frozenset[int]]) -> Mapping[int, frozenset[int]]:
            existing = current.get(validated_user_id, _EMPTY_APPLICATION_IDS)
            if validated_app_id in existing:
                return current
            updated = dict(current)
            updated[validated_user_id] = existing | {validated_app_id}
            return MappingProxyType(updated)

        return self._cache.update_if_cached(
            validated_server_id,
            updater=_apply,
            lifecycle_state=lifecycle_state,
        )

    def remove_application(
        self,
        *,
        server_id: int,
        applicant_user_id: int,
        application_id: int,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> bool:
        """Removes `application_id` for `(server_id, applicant_user_id)`; returns True iff removed."""
        validated_server_id = require_positive_int(value=server_id, name="server_id")
        validated_user_id = require_positive_int(value=applicant_user_id, name="applicant_user_id")
        validated_app_id = require_positive_int(value=application_id, name="application_id")

        def _apply(current: Mapping[int, frozenset[int]]) -> Mapping[int, frozenset[int]] | None:
            existing = current.get(validated_user_id)
            if existing is None or validated_app_id not in existing:
                return None
            remaining_for_user = existing - {validated_app_id}
            updated = dict(current)
            if remaining_for_user:
                updated[validated_user_id] = remaining_for_user
            else:
                updated.pop(validated_user_id, None)
            return MappingProxyType(updated) if updated else _EMPTY_SERVER_APPLICANTS

        return self._cache.update_if_cached(
            validated_server_id,
            updater=_apply,
            lifecycle_state=lifecycle_state,
        )

    def remove_applications(
        self,
        *,
        server_id: int,
        application_ids: Collection[int],
        lifecycle_state: DbLifecycleState | None = None,
    ) -> int:
        """Removes matching `application_ids` from `server_id`, preserving unaffected rows; returns count removed."""
        validated_server_id = require_positive_int(value=server_id, name="server_id")
        # Validate every ID before mutating so invalid input never triggers partial eviction.
        target_ids = {require_positive_int(value=app_id, name="application_id") for app_id in application_ids}
        if not target_ids:
            return 0
        removed_count = 0

        def _apply(current: Mapping[int, frozenset[int]]) -> Mapping[int, frozenset[int]] | None:
            nonlocal removed_count
            updated: dict[int, frozenset[int]] = {}
            removed_in_call = 0
            for user_id, existing in current.items():
                remaining = existing - target_ids
                removed_in_call += len(existing) - len(remaining)
                if remaining:
                    updated[user_id] = remaining
            if removed_in_call == 0:
                return None
            removed_count = removed_in_call
            return MappingProxyType(updated) if updated else _EMPTY_SERVER_APPLICANTS

        applied = self._cache.update_if_cached(
            validated_server_id,
            updater=_apply,
            lifecycle_state=lifecycle_state,
        )
        return removed_count if applied else 0

    def put_server_applicants(
        self,
        *,
        server_id: int,
        rows: Sequence[TrackedApplicationIndexRow],
        lifecycle_state: DbLifecycleState | None = None,
    ) -> bool:
        """Replaces the authoritative applicant map for `server_id` (passing `()` negatively caches it)."""
        applicant_map = _build_server_applicants_map(server_id=server_id, rows=rows)
        return self._cache.set(server_id, value=applicant_map, lifecycle_state=lifecycle_state)

    def invalidate_server(
        self,
        *,
        server_id: int,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> bool:
        """Marks `server_id` dirty in authoritative mode or drops its fallback entry."""
        validated_server_id = require_positive_int(value=server_id, name="server_id")
        return self._cache.invalidate(validated_server_id, lifecycle_state=lifecycle_state)

    def clear(self, *, lifecycle_state: DbLifecycleState | None = None) -> bool:
        """Clears all authoritative and fallback active applicant index entries."""
        return self._cache.clear(lifecycle_state=lifecycle_state)

    async def load_all(
        self,
        *,
        loader: Callable[[], Awaitable[Sequence[TrackedApplicationIndexRow]]] | None = None,
    ) -> int:
        """Loads all indexed application rows across servers into the authoritative snapshot."""
        effective_loader = loader if loader is not None else self._load_all_from_db
        loaded_count = 0

        async def _load() -> dict[int, Mapping[int, frozenset[int]]]:
            nonlocal loaded_count
            rows = await effective_loader()
            grouped: dict[int, list[TrackedApplicationIndexRow]] = {}
            seen_application_ids: set[int] = set()
            for row in rows:
                if row.application_id in seen_application_ids:
                    raise ValueError(f"Duplicate application_id '{row.application_id}' in active applicant index load")
                seen_application_ids.add(row.application_id)
                grouped.setdefault(row.server_id, []).append(row)
            loaded_count = len(rows)
            return {
                server_id: _build_server_applicants_map(server_id=server_id, rows=server_rows)
                for server_id, server_rows in grouped.items()
            }

        committed = await self._cache.load_all(loader=_load)
        return loaded_count if committed else 0

    async def get_or_load_server_applicants(
        self,
        *,
        server_id: int,
        loader: Callable[[], Awaitable[Sequence[TrackedApplicationIndexRow]]] | None = None,
    ) -> dict[int, frozenset[int]]:
        """Returns `{applicant_user_id: frozenset[app_id]}` for `server_id`, loading from DB on miss."""
        resolved = await self._get_or_load_server_mapping(server_id=server_id, loader=loader)
        return dict(resolved)

    async def get_or_load_applicant(
        self,
        *,
        server_id: int,
        applicant_user_id: int,
        loader: Callable[[], Awaitable[Sequence[TrackedApplicationIndexRow]]] | None = None,
    ) -> frozenset[int]:
        """Returns indexed application IDs for `(server_id, applicant_user_id)`, loading the server map on miss."""
        validated_user_id = require_positive_int(value=applicant_user_id, name="applicant_user_id")
        server_map = await self._get_or_load_server_mapping(server_id=server_id, loader=loader)
        return server_map.get(validated_user_id, _EMPTY_APPLICATION_IDS)


_default_active_applicant_index: Final[ActiveApplicantIndex] = ActiveApplicantIndex()


def get_active_applicant_index() -> ActiveApplicantIndex:
    """Returns the process-wide default `ActiveApplicantIndex` instance."""
    return _default_active_applicant_index


async def load_active_applicant_index() -> int:
    """Preloads all indexed applications into the process-wide default applicant index."""
    return await _default_active_applicant_index.load_all()


def clear_active_applicant_index(*, lifecycle_state: DbLifecycleState | None = None) -> bool:
    """Clears the process-wide default `ActiveApplicantIndex` instance."""
    return _default_active_applicant_index.clear(lifecycle_state=lifecycle_state)
