"""Guild-removal and server-reset mutation handlers with lookup-index synchronization."""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from data.client import DbLifecycleState
from data.guild_applications import executors, mutation_executors
from data.guild_applications.cache.active_applicants import get_active_applicant_index
from data.guild_applications.cache.config import (
    ScopedConfigMutation,
    clone_server_application_config,
    clone_server_application_guild,
    get_guild_applications_config_cache,
)
from data.guild_applications.cache.lifecycle import get_guild_applications_index_lock
from data.guild_applications.cache.tracked_threads import get_tracked_thread_index
from data.guild_applications.config_mutations.common import (
    find_guild_in_config,
    require_reloaded_config,
)
from data.guild_applications.models import GuildApplication
from data.guild_applications.mutation_validators import (
    RemoveApplicationGuildInput,
    ResetServerApplicationConfigInput,
)
from data.guild_applications.types import RemoveApplicationGuildResult, ResetServerApplicationConfigResult
from domain.guild_applications.models import GuildApplicationKey


def _evict_guild_removed_applications(
    *,
    server_id: int,
    transitioned_applications: Sequence[GuildApplication],
    lifecycle_state: DbLifecycleState,
) -> None:
    if not transitioned_applications:
        return
    app_ids = tuple(app.id for app in transitioned_applications)
    thread_ids = tuple(app.thread_id for app in transitioned_applications if app.thread_id is not None)
    # Only evict the newly transitioned GUILD_REMOVED rows so 7-day ACCEPTED/REJECTED rows remain indexed.
    get_tracked_thread_index().evict_applications(
        application_ids=app_ids,
        thread_ids=thread_ids,
        lifecycle_state=lifecycle_state,
    )
    get_active_applicant_index().remove_applications(
        server_id=server_id,
        application_ids=app_ids,
        lifecycle_state=lifecycle_state,
    )


def _invalidate_server_indexes(*, server_id: int, lifecycle_state: DbLifecycleState) -> None:
    get_tracked_thread_index().invalidate_server(
        server_id=server_id,
        lifecycle_state=lifecycle_state,
    )
    get_active_applicant_index().invalidate_server(
        server_id=server_id,
        lifecycle_state=lifecycle_state,
    )


async def handle_remove_application_guild(
    *,
    server_id: int,
    guild_config_id: int,
    curr_time: datetime,
) -> RemoveApplicationGuildResult | None:
    """Atomically transitions active apps to `guild_removed`, deletes the guild config, and syncs caches."""
    params = RemoveApplicationGuildInput(
        server_id=server_id,
        guild_config_id=guild_config_id,
        curr_time=curr_time,
    )

    async def _write(session: AsyncSession) -> RemoveApplicationGuildResult | None:
        # Lock hierarchy: server config advisory lock -> parent row -> per-guild advisory lock -> active rows.
        await mutation_executors.lock_application_config_for_update(session=session, server_id=params.server_id)
        existing_config = await executors.select_application_config(
            session=session,
            server_id=params.server_id,
            for_update=True,
        )
        target_guild = find_guild_in_config(config=existing_config, guild_config_id=params.guild_config_id)
        if existing_config is None or target_guild is None:
            return None

        guild_key = GuildApplicationKey(
            world=target_guild.world,
            normalized_guild_name=target_guild.normalized_guild_name,
        )
        await mutation_executors.lock_guild_applications_for_update(
            session=session,
            server_id=params.server_id,
            world=guild_key.world,
            normalized_guild_name=guild_key.normalized_guild_name,
        )
        active_apps = await mutation_executors.select_active_guild_applications_for_update(
            session=session,
            server_id=params.server_id,
            world=guild_key.world,
            normalized_guild_name=guild_key.normalized_guild_name,
        )
        removed_guild_snapshot = clone_server_application_guild(guild=target_guild)
        # Transition and flush BEFORE deleting the guild row so ON DELETE SET NULL satisfies CHECK constraints.
        transitioned = await mutation_executors.transition_applications_to_guild_removed(
            session=session,
            applications=active_apps,
            archive_channel_by_guild_key={guild_key: target_guild.archive_channel_id},
            curr_time=params.curr_time,
        )
        await mutation_executors.delete_application_guild_row(
            session=session,
            server_id=params.server_id,
            guild_config_id=params.guild_config_id,
        )
        await mutation_executors.upsert_server_application_config_row(
            session=session,
            server_id=params.server_id,
            curr_time=params.curr_time,
            load_guilds=False,
        )
        session.expire_all()
        reloaded = require_reloaded_config(
            config=await executors.select_application_config(session=session, server_id=params.server_id),
            server_id=params.server_id,
        )
        return RemoveApplicationGuildResult(
            removed_guild=removed_guild_snapshot,
            updated_config=reloaded,
            transitioned_applications=transitioned,
        )

    def _on_commit(result: RemoveApplicationGuildResult | None, tx: ScopedConfigMutation) -> None:
        if result is None:
            return
        tx.set(result.updated_config)
        _evict_guild_removed_applications(
            server_id=params.server_id,
            transitioned_applications=result.transitioned_applications,
            lifecycle_state=tx.lifecycle_state,
        )

    # In-process lock order: index lock (server_id) -> config cache lock (server_id).
    async with get_guild_applications_index_lock().acquire(params.server_id):
        return await get_guild_applications_config_cache().run_transaction(
            server_id=params.server_id,
            operation=_write,
            on_commit=_on_commit,
            idempotent=False,
            operation_name="guild_applications.remove_guild",
            on_ambiguous_error=lambda lifecycle_state: _invalidate_server_indexes(
                server_id=params.server_id,
                lifecycle_state=lifecycle_state,
            ),
        )


async def handle_reset_server_application_config(
    *,
    server_id: int,
    curr_time: datetime,
) -> ResetServerApplicationConfigResult | None:
    """Atomically transitions all active server apps to `guild_removed`, deletes config, and syncs caches."""
    params = ResetServerApplicationConfigInput(
        server_id=server_id,
        curr_time=curr_time,
    )

    async def _write(session: AsyncSession) -> ResetServerApplicationConfigResult | None:
        # Lock hierarchy: server config advisory lock -> parent row -> sorted per-guild advisory locks -> active rows.
        await mutation_executors.lock_application_config_for_update(session=session, server_id=params.server_id)
        existing_config = await executors.select_application_config(
            session=session,
            server_id=params.server_id,
            for_update=True,
        )
        if existing_config is None:
            return None

        archive_by_key: dict[GuildApplicationKey, int | None] = {}
        for guild in existing_config.guilds:
            key = GuildApplicationKey(world=guild.world, normalized_guild_name=guild.normalized_guild_name)
            archive_by_key[key] = guild.archive_channel_id

        for key in sorted(archive_by_key, key=lambda item: (item.world, item.normalized_guild_name)):
            await mutation_executors.lock_guild_applications_for_update(
                session=session,
                server_id=params.server_id,
                world=key.world,
                normalized_guild_name=key.normalized_guild_name,
            )

        active_apps = await mutation_executors.select_active_guild_applications_for_update(
            session=session,
            server_id=params.server_id,
        )
        # Snapshot before cascading DELETE so we avoid a redundant reload query inside the executor.
        removed_config_snapshot = clone_server_application_config(config=existing_config)
        # Transition and flush BEFORE cascading DELETE so ON DELETE SET NULL satisfies CHECK constraints.
        transitioned = await mutation_executors.transition_applications_to_guild_removed(
            session=session,
            applications=active_apps,
            archive_channel_by_guild_key=archive_by_key,
            curr_time=params.curr_time,
        )
        await mutation_executors.delete_server_application_config_row(
            session=session,
            server_id=params.server_id,
        )
        return ResetServerApplicationConfigResult(
            removed_config=removed_config_snapshot,
            transitioned_applications=transitioned,
        )

    def _on_commit(result: ResetServerApplicationConfigResult | None, tx: ScopedConfigMutation) -> None:
        if result is None:
            return
        tx.delete()
        _evict_guild_removed_applications(
            server_id=params.server_id,
            transitioned_applications=result.transitioned_applications,
            lifecycle_state=tx.lifecycle_state,
        )

    # In-process lock order: index lock (server_id) -> config cache lock (server_id).
    async with get_guild_applications_index_lock().acquire(params.server_id):
        return await get_guild_applications_config_cache().run_transaction(
            server_id=params.server_id,
            operation=_write,
            on_commit=_on_commit,
            idempotent=False,
            operation_name="guild_applications.reset_server_config",
            on_ambiguous_error=lambda lifecycle_state: _invalidate_server_indexes(
                server_id=params.server_id,
                lifecycle_state=lifecycle_state,
            ),
        )
