"""Validation and cache-routing query handlers for guild applications."""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from data.common.retry import run_read
from data.guild_applications import executors
from data.guild_applications.cache.active_applicants import get_active_applicant_index
from data.guild_applications.cache.config import (
    default_server_application_config,
    get_guild_applications_config_cache,
)
from data.guild_applications.cache.index_common import (
    TrackedApplicationIndexRow,
    TrackedApplicationThread,
)
from data.guild_applications.cache.tracked_threads import get_tracked_thread_index
from data.guild_applications.models import (
    GuildApplication,
    ServerApplicationConfig,
    ServerApplicationGuild,
)
from data.guild_applications.validators import (
    GetActiveApplicationsForThreadHealthCheckInput,
    GetActiveGuildApplicationInput,
    GetAllIndexedApplicationRowsInput,
    GetApplicantApplicationsInput,
    GetApplicantIndexedApplicationsInput,
    GetApplicationGuildConfigByKeyInput,
    GetApplicationGuildConfigInput,
    GetApplicationsDueForKeepaliveInput,
    GetApplicationsDueForThreadDeletionInput,
    GetExpiredDraftApplicationsInput,
    GetGuildApplicationByThreadInput,
    GetGuildApplicationInput,
    GetGuildApplicationsByStatusInput,
    GetGuildApplicationStatusCountsInput,
    GetGuildWaitlistEntriesInput,
    GetIndexedApplicantApplicationIdsInput,
    GetPendingRemovalCleanupInput,
    GetResolvedApplicationsWithOpenThreadsInput,
    GetServerActiveApplicationCountsInput,
    GetServerApplicationConfigInput,
    GetTrackedApplicationThreadInput,
    GetWaitlistPendingByOfferedTimeInput,
    HasActiveWaitlistWithRoleInput,
)
from domain.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from domain.guild_applications.constants import GuildApplicationStatus
from domain.guild_applications.models import (
    GuildApplicationStatusCounts,
    MaintenanceApplicationTarget,
    ServerActiveApplicationCounts,
    WaitlistEntry,
)


async def handle_get_server_application_config(
    *,
    server_id: int,
    use_cache: bool = True,
) -> ServerApplicationConfig:
    """Validates `server_id` and returns the server's application config from cache or PostgreSQL."""
    params = GetServerApplicationConfigInput(server_id=server_id, use_cache=use_cache)
    if params.use_cache:
        return await get_guild_applications_config_cache().get_or_load_config(server_id=params.server_id)

    async def _read(session: AsyncSession) -> ServerApplicationConfig | None:
        return await executors.select_application_config(session=session, server_id=params.server_id)

    loaded = await run_read(_read)
    if loaded is None:
        return default_server_application_config(server_id=params.server_id)
    return loaded


async def handle_get_all_server_application_configs() -> list[ServerApplicationConfig]:
    """Reads all persisted server application configs directly from PostgreSQL."""

    async def _read(session: AsyncSession) -> list[ServerApplicationConfig]:
        return await executors.select_all_application_configs(session=session)

    return await run_read(_read)


async def handle_get_application_guild_config(
    *,
    server_id: int,
    guild_config_id: int,
    use_cache: bool = True,
) -> ServerApplicationGuild | None:
    """Validates inputs and returns one guild application config by surrogate ID."""
    params = GetApplicationGuildConfigInput(
        server_id=server_id,
        guild_config_id=guild_config_id,
        use_cache=use_cache,
    )
    if params.use_cache:
        return await get_guild_applications_config_cache().get_or_load_guild_config(
            server_id=params.server_id,
            guild_config_id=params.guild_config_id,
        )

    async def _read(session: AsyncSession) -> ServerApplicationGuild | None:
        return await executors.select_application_guild_by_id(
            session=session,
            server_id=params.server_id,
            guild_config_id=params.guild_config_id,
        )

    return await run_read(_read)


async def handle_get_application_guild_config_by_key(
    *,
    server_id: int,
    normalized_guild_name: str,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    use_cache: bool = True,
) -> ServerApplicationGuild | None:
    """Validates inputs and returns one guild application config by `(world, normalized_guild_name)`."""
    params = GetApplicationGuildConfigByKeyInput(
        server_id=server_id,
        normalized_guild_name=normalized_guild_name,
        world=world,
        use_cache=use_cache,
    )
    if params.use_cache:
        return await get_guild_applications_config_cache().get_or_load_guild_config_by_key(
            server_id=params.server_id,
            world=params.world,
            normalized_guild_name=params.normalized_guild_name,
        )

    async def _read(session: AsyncSession) -> ServerApplicationGuild | None:
        return await executors.select_application_guild_by_key(
            session=session,
            server_id=params.server_id,
            world=params.world,
            normalized_guild_name=params.normalized_guild_name,
        )

    return await run_read(_read)


async def handle_get_guild_application(
    *,
    application_id: int,
    server_id: int | None = None,
) -> GuildApplication | None:
    """Validates IDs and fetches one `GuildApplication` row by primary key."""
    params = GetGuildApplicationInput(application_id=application_id, server_id=server_id)

    async def _read(session: AsyncSession) -> GuildApplication | None:
        return await executors.select_guild_application(
            session=session,
            application_id=params.application_id,
            server_id=params.server_id,
        )

    return await run_read(_read)


async def handle_get_guild_application_by_thread(
    *,
    thread_id: int,
    server_id: int | None = None,
) -> GuildApplication | None:
    """Validates IDs and fetches one `GuildApplication` row by Discord `thread_id`."""
    params = GetGuildApplicationByThreadInput(thread_id=thread_id, server_id=server_id)

    async def _read(session: AsyncSession) -> GuildApplication | None:
        return await executors.select_guild_application_by_thread(
            session=session,
            thread_id=params.thread_id,
            server_id=params.server_id,
        )

    return await run_read(_read)


async def handle_get_active_guild_application(
    *,
    server_id: int,
    normalized_guild_name: str,
    applicant_user_id: int,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> GuildApplication | None:
    """Validates inputs and returns the applicant's active application for one guild, if any."""
    params = GetActiveGuildApplicationInput(
        server_id=server_id,
        normalized_guild_name=normalized_guild_name,
        applicant_user_id=applicant_user_id,
        world=world,
    )

    async def _read(session: AsyncSession) -> GuildApplication | None:
        return await executors.select_active_guild_application(
            session=session,
            server_id=params.server_id,
            world=params.world,
            normalized_guild_name=params.normalized_guild_name,
            applicant_user_id=params.applicant_user_id,
        )

    return await run_read(_read)


async def handle_get_resolved_applications_with_open_threads(
    *,
    server_id: int,
    normalized_guild_name: str,
    applicant_user_id: int,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> list[GuildApplication]:
    """Validates inputs and returns resolved applications with open 7-day threads for one applicant and guild."""
    params = GetResolvedApplicationsWithOpenThreadsInput(
        server_id=server_id,
        normalized_guild_name=normalized_guild_name,
        applicant_user_id=applicant_user_id,
        world=world,
    )

    async def _read(session: AsyncSession) -> list[GuildApplication]:
        return await executors.select_resolved_applications_with_open_threads(
            session=session,
            server_id=params.server_id,
            world=params.world,
            normalized_guild_name=params.normalized_guild_name,
            applicant_user_id=params.applicant_user_id,
        )

    return await run_read(_read)


async def handle_get_tracked_application_thread(
    *,
    thread_id: int,
    use_cache: bool = True,
) -> TrackedApplicationThread | None:
    """Validates `thread_id` and returns its tracked thread entry from cache or PostgreSQL."""
    params = GetTrackedApplicationThreadInput(thread_id=thread_id, use_cache=use_cache)
    if params.use_cache:
        return await get_tracked_thread_index().get_or_load_thread(thread_id=params.thread_id)

    async def _read(session: AsyncSession) -> TrackedApplicationThread | None:
        return await executors.select_tracked_thread(session=session, thread_id=params.thread_id)

    return await run_read(_read)


async def handle_get_indexed_applicant_application_ids(
    *,
    server_id: int,
    applicant_user_id: int,
    use_cache: bool = True,
) -> frozenset[int]:
    """Validates IDs and returns indexed application IDs for an applicant from cache or PostgreSQL."""
    params = GetIndexedApplicantApplicationIdsInput(
        server_id=server_id,
        applicant_user_id=applicant_user_id,
        use_cache=use_cache,
    )
    if params.use_cache:
        return await get_active_applicant_index().get_or_load_applicant(
            server_id=params.server_id,
            applicant_user_id=params.applicant_user_id,
        )

    async def _read(session: AsyncSession) -> frozenset[int]:
        return await executors.select_indexed_applicant_application_ids(
            session=session,
            server_id=params.server_id,
            applicant_user_id=params.applicant_user_id,
        )

    return await run_read(_read)


async def handle_get_applicant_applications(
    *,
    server_id: int,
    applicant_user_id: int,
    statuses: Sequence[GuildApplicationStatus | str] | None = None,
) -> list[GuildApplication]:
    """Validates inputs and returns an applicant's applications in a server."""
    # Validate via model_validate so raw strings fail the non-string iterable check cleanly.
    params = GetApplicantApplicationsInput.model_validate(
        {
            "server_id": server_id,
            "applicant_user_id": applicant_user_id,
            "statuses": statuses,
        }
    )
    if params.statuses == ():
        return []

    async def _read(session: AsyncSession) -> list[GuildApplication]:
        return await executors.select_applicant_applications(
            session=session,
            server_id=params.server_id,
            applicant_user_id=params.applicant_user_id,
            statuses=params.statuses,
        )

    return await run_read(_read)


async def handle_get_applicant_indexed_applications(
    *,
    server_id: int,
    applicant_user_id: int,
) -> list[GuildApplication]:
    """Validates IDs and returns an applicant's active and 7-day-resolved open-thread applications."""
    params = GetApplicantIndexedApplicationsInput(
        server_id=server_id,
        applicant_user_id=applicant_user_id,
    )

    async def _read(session: AsyncSession) -> list[GuildApplication]:
        return await executors.select_applicant_indexed_applications(
            session=session,
            server_id=params.server_id,
            applicant_user_id=params.applicant_user_id,
        )

    return await run_read(_read)


async def handle_get_all_indexed_application_rows(
    *,
    server_id: int | None = None,
    require_thread_id: bool = False,
) -> tuple[TrackedApplicationIndexRow, ...]:
    """Validates filters and returns lightweight projection rows for lookup indexes."""
    params = GetAllIndexedApplicationRowsInput(
        server_id=server_id,
        require_thread_id=require_thread_id,
    )

    async def _read(session: AsyncSession) -> tuple[TrackedApplicationIndexRow, ...]:
        return await executors.select_indexed_applications(
            session=session,
            server_id=params.server_id,
            require_thread_id=params.require_thread_id,
        )

    return await run_read(_read)


async def handle_get_guild_applications_by_status(
    *,
    server_id: int,
    normalized_guild_name: str,
    statuses: Sequence[GuildApplicationStatus | str],
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> list[GuildApplication]:
    """Validates inputs and returns applications for one guild matching `statuses`."""
    # Validate via model_validate so raw strings fail the non-string iterable check cleanly.
    params = GetGuildApplicationsByStatusInput.model_validate(
        {
            "server_id": server_id,
            "normalized_guild_name": normalized_guild_name,
            "statuses": statuses,
            "world": world,
        }
    )
    if params.statuses == ():
        return []

    async def _read(session: AsyncSession) -> list[GuildApplication]:
        return await executors.select_guild_applications_by_status(
            session=session,
            server_id=params.server_id,
            world=params.world,
            normalized_guild_name=params.normalized_guild_name,
            statuses=params.statuses,
        )

    return await run_read(_read)


async def handle_get_guild_waitlist_entries(
    *,
    server_id: int,
    normalized_guild_name: str,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    include_pending: bool = True,
) -> list[WaitlistEntry]:
    """Validates inputs and returns ordered lightweight waitlist entries for one guild."""
    params = GetGuildWaitlistEntriesInput(
        server_id=server_id,
        normalized_guild_name=normalized_guild_name,
        world=world,
        include_pending=include_pending,
    )

    async def _read(session: AsyncSession) -> list[WaitlistEntry]:
        return await executors.select_guild_waitlist_entries(
            session=session,
            server_id=params.server_id,
            world=params.world,
            normalized_guild_name=params.normalized_guild_name,
            include_pending=params.include_pending,
        )

    return await run_read(_read)


async def handle_get_guild_application_status_counts(
    *,
    server_id: int,
    normalized_guild_name: str,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> GuildApplicationStatusCounts:
    """Validates inputs and counts active applications by status for one guild."""
    params = GetGuildApplicationStatusCountsInput(
        server_id=server_id,
        normalized_guild_name=normalized_guild_name,
        world=world,
    )

    async def _read(session: AsyncSession) -> GuildApplicationStatusCounts:
        return await executors.select_guild_application_status_counts(
            session=session,
            server_id=params.server_id,
            world=params.world,
            normalized_guild_name=params.normalized_guild_name,
        )

    return await run_read(_read)


async def handle_get_server_active_application_counts(
    *,
    server_id: int,
) -> ServerActiveApplicationCounts:
    """Validates `server_id` and counts active applications across all guilds in that server."""
    params = GetServerActiveApplicationCountsInput(server_id=server_id)

    async def _read(session: AsyncSession) -> ServerActiveApplicationCounts:
        return await executors.select_server_active_application_counts(
            session=session,
            server_id=params.server_id,
        )

    return await run_read(_read)


async def handle_get_applications_pending_removal_card_cleanup(
    *,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[GuildApplication]:
    """Validates filters and returns guild-removed applications awaiting card cleanup."""
    params = GetPendingRemovalCleanupInput(server_id=server_id, limit=limit)

    async def _read(session: AsyncSession) -> list[GuildApplication]:
        return await executors.select_applications_pending_removal_card_cleanup(
            session=session,
            server_id=params.server_id,
            limit=params.limit,
        )

    return await run_read(_read)


async def handle_get_applications_pending_removal_thread_cleanup(
    *,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    """Validates filters and returns guild-removed applications awaiting thread notice cleanup."""
    params = GetPendingRemovalCleanupInput(server_id=server_id, limit=limit)

    async def _read(session: AsyncSession) -> list[MaintenanceApplicationTarget]:
        return await executors.select_applications_pending_removal_thread_cleanup(
            session=session,
            server_id=params.server_id,
            limit=params.limit,
        )

    return await run_read(_read)


async def handle_get_applications_pending_removal_waitlist_role_cleanup(
    *,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    """Validates filters and returns guild-removed applications awaiting Waitlist Role cleanup."""
    params = GetPendingRemovalCleanupInput(server_id=server_id, limit=limit)

    async def _read(session: AsyncSession) -> list[MaintenanceApplicationTarget]:
        return await executors.select_applications_pending_removal_waitlist_role_cleanup(
            session=session,
            server_id=params.server_id,
            limit=params.limit,
        )

    return await run_read(_read)


async def handle_has_active_waitlist_with_role(
    *,
    server_id: int,
    applicant_user_id: int,
    role_id: int,
    exclude_application_id: int | None = None,
) -> bool:
    """Validates IDs and checks whether the applicant holds another confirmed `waitlisted` row with `role_id`."""
    params = HasActiveWaitlistWithRoleInput(
        server_id=server_id,
        applicant_user_id=applicant_user_id,
        role_id=role_id,
        exclude_application_id=exclude_application_id,
    )

    async def _read(session: AsyncSession) -> bool:
        return await executors.select_has_active_waitlist_with_role(
            session=session,
            server_id=params.server_id,
            applicant_user_id=params.applicant_user_id,
            role_id=params.role_id,
            exclude_application_id=params.exclude_application_id,
        )

    return await run_read(_read)


async def handle_get_active_applications_for_thread_health_check(
    *,
    null_thread_created_before: datetime,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    """Validates filters and returns active applications requiring thread health checks."""
    params = GetActiveApplicationsForThreadHealthCheckInput(
        null_thread_created_before=null_thread_created_before,
        server_id=server_id,
        limit=limit,
    )

    async def _read(session: AsyncSession) -> list[MaintenanceApplicationTarget]:
        return await executors.select_active_applications_for_thread_health_check(
            session=session,
            null_thread_created_before=params.null_thread_created_before,
            server_id=params.server_id,
            limit=params.limit,
        )

    return await run_read(_read)


async def handle_get_expired_draft_applications(
    *,
    inactive_before: datetime,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    """Validates filters and returns abandoned draft applications inactive at or before `inactive_before`."""
    params = GetExpiredDraftApplicationsInput(
        inactive_before=inactive_before,
        server_id=server_id,
        limit=limit,
    )

    async def _read(session: AsyncSession) -> list[MaintenanceApplicationTarget]:
        return await executors.select_expired_draft_applications(
            session=session,
            inactive_before=params.inactive_before,
            server_id=params.server_id,
            limit=params.limit,
        )

    return await run_read(_read)


async def handle_get_expired_waitlist_pending_applications(
    *,
    offered_before: datetime,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    """Validates filters and returns `waitlist_pending` rows due for expiry."""
    params = GetWaitlistPendingByOfferedTimeInput(
        offered_before=offered_before,
        server_id=server_id,
        limit=limit,
    )

    async def _read(session: AsyncSession) -> list[MaintenanceApplicationTarget]:
        return await executors.select_expired_waitlist_pending_applications(
            session=session,
            offered_before=params.offered_before,
            server_id=params.server_id,
            limit=params.limit,
        )

    return await run_read(_read)


async def handle_get_waitlist_pending_applications_needing_reminder(
    *,
    offered_before: datetime,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    """Validates filters and returns `waitlist_pending` rows due for a reminder ping."""
    params = GetWaitlistPendingByOfferedTimeInput(
        offered_before=offered_before,
        server_id=server_id,
        limit=limit,
    )

    async def _read(session: AsyncSession) -> list[MaintenanceApplicationTarget]:
        return await executors.select_waitlist_pending_applications_needing_reminder(
            session=session,
            offered_before=params.offered_before,
            server_id=params.server_id,
            limit=params.limit,
        )

    return await run_read(_read)


async def handle_get_applications_due_for_keepalive(
    *,
    keepalive_before: datetime,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    """Validates filters and returns `open` applications due for a keepalive ping."""
    params = GetApplicationsDueForKeepaliveInput(
        keepalive_before=keepalive_before,
        server_id=server_id,
        limit=limit,
    )

    async def _read(session: AsyncSession) -> list[MaintenanceApplicationTarget]:
        return await executors.select_applications_due_for_keepalive(
            session=session,
            keepalive_before=params.keepalive_before,
            server_id=params.server_id,
            limit=params.limit,
        )

    return await run_read(_read)


async def handle_get_applications_due_for_thread_deletion(
    *,
    delete_before: datetime,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    """Validates filters and returns waitlisted or resolved applications whose threads are due for deletion."""
    params = GetApplicationsDueForThreadDeletionInput(
        delete_before=delete_before,
        server_id=server_id,
        limit=limit,
    )

    async def _read(session: AsyncSession) -> list[MaintenanceApplicationTarget]:
        return await executors.select_applications_due_for_thread_deletion(
            session=session,
            delete_before=params.delete_before,
            server_id=params.server_id,
            limit=params.limit,
        )

    return await run_read(_read)
