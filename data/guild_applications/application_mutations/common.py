"""Shared transaction, locking, field-copy, and lookup-index helpers for guild application mutations."""

from collections.abc import Awaitable, Callable, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from data import client
from data.client import DbLifecycleState
from data.common.cache_mutations import invoke_ambiguous_error_safely, should_invalidate_cache_on_error
from data.common.retry import run_transaction
from data.guild_applications import executors, mutation_executors
from data.guild_applications.cache.active_applicants import get_active_applicant_index
from data.guild_applications.cache.index_common import TrackedApplicationThread
from data.guild_applications.cache.lifecycle import get_guild_applications_index_lock
from data.guild_applications.cache.tracked_threads import get_tracked_thread_index
from data.guild_applications.models import GuildApplication
from domain.guild_applications.constants import (
    ACTIVE_GUILD_APPLICATION_STATUSES,
    RESOLVED_DECISION_GUILD_APPLICATION_STATUSES,
)
from utils.types import UnsetType


def _is_application_indexed(*, application: GuildApplication) -> bool:
    """Mirrors `executors.indexed_applications_filter()` for synchronous post-commit cache sync."""
    if application.status in ACTIVE_GUILD_APPLICATION_STATUSES:
        return True
    return (
        application.status in RESOLVED_DECISION_GUILD_APPLICATION_STATUSES
        and application.thread_id is not None
        and application.thread_delete_after is not None
        and application.thread_deleted_at is None
    )


def apply_unset_fields(*, target: GuildApplication, source: object, field_names: Sequence[str]) -> None:
    """Copies every named field from `source` to `target` unless its value is the `UNSET` sentinel."""
    for field_name in field_names:
        value = getattr(source, field_name)
        if not isinstance(value, UnsetType):
            setattr(target, field_name, value)


def sync_indexes_for_application(
    *,
    application: GuildApplication,
    previous_thread_id: int | None,
    lifecycle_state: DbLifecycleState,
) -> None:
    """Synchronizes `TrackedThreadIndex` and `ActiveApplicantIndex` to match the committed row."""
    thread_index = get_tracked_thread_index()
    applicant_index = get_active_applicant_index()
    if _is_application_indexed(application=application):
        applicant_index.add_application(
            server_id=application.server_id,
            applicant_user_id=application.applicant_user_id,
            application_id=application.id,
            lifecycle_state=lifecycle_state,
        )
        if application.thread_id is not None:
            thread_index.put_thread(
                entry=TrackedApplicationThread(
                    thread_id=application.thread_id,
                    server_id=application.server_id,
                    application_id=application.id,
                    applicant_user_id=application.applicant_user_id,
                ),
                lifecycle_state=lifecycle_state,
            )
            if previous_thread_id is not None and previous_thread_id != application.thread_id:
                thread_index.evict_thread(
                    thread_id=previous_thread_id,
                    lifecycle_state=lifecycle_state,
                )
        else:
            thread_index.evict_application(
                application_id=application.id,
                thread_id=previous_thread_id,
                lifecycle_state=lifecycle_state,
            )
        return

    # Non-indexed terminal row: remove from both lookup indexes, including any replaced thread ID.
    applicant_index.remove_application(
        server_id=application.server_id,
        applicant_user_id=application.applicant_user_id,
        application_id=application.id,
        lifecycle_state=lifecycle_state,
    )
    thread_ids = tuple(dict.fromkeys(tid for tid in (previous_thread_id, application.thread_id) if tid is not None))
    thread_index.evict_applications(
        application_ids=(application.id,),
        thread_ids=thread_ids,
        lifecycle_state=lifecycle_state,
    )


def invalidate_application_indexes(
    *,
    server_id: int,
    application_id: int,
    lifecycle_state: DbLifecycleState,
    thread_ids: Sequence[int | None] = (),
) -> None:
    """Conservatively invalidates lookup indexes after an ambiguous commit or cancellation."""
    thread_index = get_tracked_thread_index()
    # Explicitly invalidate every known thread ID because fresh or replacement threads may not
    # be present in the reverse map yet (leaving authoritative negative hits in place otherwise).
    for thread_id in dict.fromkeys(tid for tid in thread_ids if tid is not None):
        thread_index.invalidate_thread(
            thread_id=thread_id,
            lifecycle_state=lifecycle_state,
        )
    thread_index.invalidate_application(
        application_id=application_id,
        lifecycle_state=lifecycle_state,
    )
    get_active_applicant_index().invalidate_server(
        server_id=server_id,
        lifecycle_state=lifecycle_state,
    )


async def lock_guild_and_application(
    *,
    session: AsyncSession,
    server_id: int,
    application_id: int,
) -> GuildApplication | None:
    """Acquires the per-guild advisory lock BEFORE taking `FOR UPDATE` on the application row."""
    identity = await mutation_executors.select_application_guild_identity(
        session=session,
        application_id=application_id,
        server_id=server_id,
    )
    if identity is None:
        return None
    await mutation_executors.lock_guild_applications_for_update(
        session=session,
        server_id=server_id,
        world=identity.world,
        normalized_guild_name=identity.normalized_guild_name,
    )
    return await executors.select_guild_application(
        session=session,
        application_id=application_id,
        server_id=server_id,
        for_update=True,
    )


async def run_application_transaction[R](
    *,
    operation: Callable[[AsyncSession], Awaitable[R]],
    on_commit: Callable[[R, DbLifecycleState], object],
    on_ambiguous_error: Callable[[DbLifecycleState], object] | None = None,
    index_lock_server_id: int | None = None,
    idempotent: bool = False,
    operation_name: str | None = None,
) -> R:
    """Runs an application DB transaction and applies index updates or ambiguous-commit invalidation."""

    async def _execute() -> R:
        lifecycle_state = client.get_db_lifecycle_state()
        try:
            result = await run_transaction(
                operation,
                idempotent=idempotent,
                operation_name=operation_name,
            )
        except BaseException as err:
            if should_invalidate_cache_on_error(exc=err):
                invoke_ambiguous_error_safely(on_ambiguous_error=on_ambiguous_error, lifecycle_state=lifecycle_state)
            raise

        try:
            on_commit(result, lifecycle_state)
        except BaseException:
            invoke_ambiguous_error_safely(on_ambiguous_error=on_ambiguous_error, lifecycle_state=lifecycle_state)
            raise
        return result

    if index_lock_server_id is not None:
        async with get_guild_applications_index_lock().acquire(index_lock_server_id):
            return await _execute()
    return await _execute()
