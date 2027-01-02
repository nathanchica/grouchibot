"""Public async query entrypoints for the guild applications data layer."""

from collections.abc import Sequence
from datetime import datetime

from data.guild_applications.cache.index_common import (
    TrackedApplicationIndexRow,
    TrackedApplicationThread,
)
from data.guild_applications.models import (
    GuildApplication,
    ServerApplicationConfig,
    ServerApplicationGuild,
)
from data.guild_applications.query_handlers import (
    handle_get_active_applications_for_thread_health_check,
    handle_get_active_guild_application,
    handle_get_all_indexed_application_rows,
    handle_get_all_server_application_configs,
    handle_get_applicant_applications,
    handle_get_applicant_indexed_applications,
    handle_get_application_guild_config,
    handle_get_application_guild_config_by_key,
    handle_get_applications_due_for_keepalive,
    handle_get_applications_due_for_thread_deletion,
    handle_get_applications_pending_removal_card_cleanup,
    handle_get_applications_pending_removal_thread_cleanup,
    handle_get_applications_pending_removal_waitlist_role_cleanup,
    handle_get_expired_draft_applications,
    handle_get_expired_waitlist_pending_applications,
    handle_get_guild_application,
    handle_get_guild_application_by_thread,
    handle_get_guild_application_status_counts,
    handle_get_guild_applications_by_status,
    handle_get_guild_waitlist_entries,
    handle_get_indexed_applicant_application_ids,
    handle_get_resolved_applications_with_open_threads,
    handle_get_server_active_application_counts,
    handle_get_server_application_config,
    handle_get_tracked_application_thread,
    handle_get_waitlist_pending_applications_needing_reminder,
    handle_has_active_waitlist_with_role,
)
from domain.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from domain.guild_applications.constants import GuildApplicationStatus
from domain.guild_applications.models import (
    GuildApplicationStatusCounts,
    MaintenanceApplicationTarget,
    ServerActiveApplicationCounts,
    WaitlistEntry,
)


async def get_server_application_config(
    *,
    server_id: int,
    use_cache: bool = True,
) -> ServerApplicationConfig:
    """Returns a server's guild applications config, falling back to an unsaved default when unset.

    Args:
        server_id: Discord server snowflake ID.
        use_cache: Whether to read from the startup-preloaded config cache when available.

    Returns:
        The persisted `ServerApplicationConfig` (with `guilds`, `roles`, and `questions` loaded),
        or an unsaved default `ServerApplicationConfig` if no row exists for `server_id`.
    """
    return await handle_get_server_application_config(server_id=server_id, use_cache=use_cache)


async def get_all_server_application_configs() -> list[ServerApplicationConfig]:
    """Returns all persisted server application configs ordered by `server_id` ascending.

    Returns:
        List of all stored `ServerApplicationConfig` rows with `guilds`, `roles`, and `questions`
        eagerly loaded.
    """
    return await handle_get_all_server_application_configs()


async def get_application_guild_config(
    *,
    server_id: int,
    guild_config_id: int,
    use_cache: bool = True,
) -> ServerApplicationGuild | None:
    """Returns a guild application config by surrogate ID scoped to `server_id`.

    Args:
        server_id: Discord server snowflake ID.
        guild_config_id: Positive primary key ID of the `server_application_guilds` row.
        use_cache: Whether to read from the startup-preloaded config cache when available.

    Returns:
        The matching `ServerApplicationGuild` (with `roles` and `questions` loaded, and without
        attaching `application_config`), or `None` if no matching guild exists.
    """
    return await handle_get_application_guild_config(
        server_id=server_id,
        guild_config_id=guild_config_id,
        use_cache=use_cache,
    )


async def get_application_guild_config_by_key(
    *,
    server_id: int,
    normalized_guild_name: str,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    use_cache: bool = True,
) -> ServerApplicationGuild | None:
    """Returns a guild application config by `(server_id, world, normalized_guild_name)`.

    Args:
        server_id: Discord server snowflake ID.
        normalized_guild_name: Guild name or case-insensitive NFC-normalized guild key.
        world: ClassicRank world identifier (normalized lowercase; defaults to `windia`).
        use_cache: Whether to read from the startup-preloaded config cache when available.

    Returns:
        The matching `ServerApplicationGuild` (with `roles` and `questions` loaded, and without
        attaching `application_config`), or `None` if no matching guild exists.
    """
    return await handle_get_application_guild_config_by_key(
        server_id=server_id,
        normalized_guild_name=normalized_guild_name,
        world=world,
        use_cache=use_cache,
    )


async def get_guild_application(
    *,
    application_id: int,
    server_id: int | None = None,
) -> GuildApplication | None:
    """Returns a single `GuildApplication` by primary key, optionally guarded by `server_id`.

    Args:
        application_id: Positive primary key ID of the `guild_applications` row.
        server_id: Optional Discord server snowflake ID guard ensuring tenant isolation.

    Returns:
        The matching `GuildApplication` row loaded directly from PostgreSQL, or `None` if absent.
    """
    return await handle_get_guild_application(application_id=application_id, server_id=server_id)


async def get_guild_application_by_thread(
    *,
    thread_id: int,
    server_id: int | None = None,
) -> GuildApplication | None:
    """Returns a single `GuildApplication` by Discord `thread_id`, optionally guarded by `server_id`.

    Args:
        thread_id: Discord private application thread snowflake ID.
        server_id: Optional Discord server snowflake ID guard ensuring tenant isolation.

    Returns:
        The matching `GuildApplication` row loaded directly from PostgreSQL, or `None` if absent.
    """
    return await handle_get_guild_application_by_thread(thread_id=thread_id, server_id=server_id)


async def get_active_guild_application(
    *,
    server_id: int,
    normalized_guild_name: str,
    applicant_user_id: int,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> GuildApplication | None:
    """Returns an applicant's single active application for a guild, or `None` if absent.

    Args:
        server_id: Discord server snowflake ID.
        normalized_guild_name: Guild name or case-insensitive NFC-normalized guild key.
        applicant_user_id: Applicant Discord user snowflake ID.
        world: ClassicRank world identifier (normalized lowercase; defaults to `windia`).

    Returns:
        The active `GuildApplication` (`draft`, `open`, `waitlist_pending`, or `waitlisted`), or
        `None` if the applicant has no active application for that guild.
    """
    return await handle_get_active_guild_application(
        server_id=server_id,
        normalized_guild_name=normalized_guild_name,
        applicant_user_id=applicant_user_id,
        world=world,
    )


async def get_resolved_applications_with_open_threads(
    *,
    server_id: int,
    normalized_guild_name: str,
    applicant_user_id: int,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> list[GuildApplication]:
    """Returns accepted/rejected applications for an applicant and guild whose 7-day threads remain open.

    Args:
        server_id: Discord server snowflake ID.
        normalized_guild_name: Guild name or case-insensitive NFC-normalized guild key.
        applicant_user_id: Applicant Discord user snowflake ID.
        world: ClassicRank world identifier (normalized lowercase; defaults to `windia`).

    Returns:
        List of `accepted`/`rejected` `GuildApplication` rows with non-null `thread_id`, non-null
        `thread_delete_after`, and null `thread_deleted_at`, ordered by `resolved_at` descending
        then `id` descending.
    """
    return await handle_get_resolved_applications_with_open_threads(
        server_id=server_id,
        normalized_guild_name=normalized_guild_name,
        applicant_user_id=applicant_user_id,
        world=world,
    )


async def get_tracked_application_thread(
    *,
    thread_id: int,
    use_cache: bool = True,
) -> TrackedApplicationThread | None:
    """Returns the tracked thread index entry for `thread_id`, or `None` if untracked.

    Args:
        thread_id: Discord thread snowflake ID to look up.
        use_cache: Whether to read from the startup-preloaded `TrackedThreadIndex`.

    Returns:
        The matching `TrackedApplicationThread` if the thread belongs to an active application or a
        7-day `accepted`/`rejected` application pending deletion, otherwise `None`.
    """
    return await handle_get_tracked_application_thread(thread_id=thread_id, use_cache=use_cache)


async def get_indexed_applicant_application_ids(
    *,
    server_id: int,
    applicant_user_id: int,
    use_cache: bool = True,
) -> frozenset[int]:
    """Returns active and 7-day-resolved open-thread application IDs for `(server_id, applicant_user_id)`.

    Args:
        server_id: Discord server snowflake ID.
        applicant_user_id: Applicant Discord user snowflake ID.
        use_cache: Whether to read from the startup-preloaded `ActiveApplicantIndex`.

    Returns:
        Immutable `frozenset` of matching `guild_applications.id` values (empty if none exist).
    """
    return await handle_get_indexed_applicant_application_ids(
        server_id=server_id,
        applicant_user_id=applicant_user_id,
        use_cache=use_cache,
    )


async def get_applicant_applications(
    *,
    server_id: int,
    applicant_user_id: int,
    statuses: Sequence[GuildApplicationStatus | str] | None = None,
) -> list[GuildApplication]:
    """Returns an applicant's applications in a server, optionally filtered to `statuses`.

    Args:
        server_id: Discord server snowflake ID.
        applicant_user_id: Applicant Discord user snowflake ID.
        statuses: Optional non-string sequence of `GuildApplicationStatus` values (deduplicated).
            `None` returns all statuses; an empty sequence short-circuits to `[]` with no DB query.

    Returns:
        List of matching `GuildApplication` rows ordered by `created_at` ascending then `id`
        ascending.
    """
    return await handle_get_applicant_applications(
        server_id=server_id,
        applicant_user_id=applicant_user_id,
        statuses=statuses,
    )


async def get_applicant_indexed_applications(
    *,
    server_id: int,
    applicant_user_id: int,
) -> list[GuildApplication]:
    """Returns all active and 7-day-resolved open-thread applications for an applicant in a server.

    Args:
        server_id: Discord server snowflake ID.
        applicant_user_id: Applicant Discord user snowflake ID.

    Returns:
        List of matching `GuildApplication` rows ordered by `created_at` ascending then `id`
        ascending.
    """
    return await handle_get_applicant_indexed_applications(
        server_id=server_id,
        applicant_user_id=applicant_user_id,
    )


async def get_all_indexed_application_rows(
    *,
    server_id: int | None = None,
    require_thread_id: bool = False,
) -> tuple[TrackedApplicationIndexRow, ...]:
    """Returns lightweight index projection rows for active and pending-cleanup resolved applications.

    Args:
        server_id: Optional Discord server snowflake ID filter.
        require_thread_id: When `True`, exclude rows where `thread_id` is `NULL`.

    Returns:
        Tuple of `TrackedApplicationIndexRow` projections ordered by `application_id` ascending.
    """
    return await handle_get_all_indexed_application_rows(
        server_id=server_id,
        require_thread_id=require_thread_id,
    )


async def get_guild_applications_by_status(
    *,
    server_id: int,
    normalized_guild_name: str,
    statuses: Sequence[GuildApplicationStatus | str],
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> list[GuildApplication]:
    """Returns all applications for a guild matching `statuses`, ordered oldest first.

    Args:
        server_id: Discord server snowflake ID.
        normalized_guild_name: Guild name or case-insensitive NFC-normalized guild key.
        statuses: Non-string sequence of `GuildApplicationStatus` values (deduplicated). An empty
            sequence short-circuits to `[]` with no DB query.
        world: ClassicRank world identifier (normalized lowercase; defaults to `windia`).

    Returns:
        List of matching `GuildApplication` rows ordered by `created_at` ascending then `id`
        ascending.
    """
    return await handle_get_guild_applications_by_status(
        server_id=server_id,
        normalized_guild_name=normalized_guild_name,
        statuses=statuses,
        world=world,
    )


async def get_guild_waitlist_entries(
    *,
    server_id: int,
    normalized_guild_name: str,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    include_pending: bool = True,
) -> list[WaitlistEntry]:
    """Returns ordered lightweight waitlist entries for a guild.

    Args:
        server_id: Discord server snowflake ID.
        normalized_guild_name: Guild name or case-insensitive NFC-normalized guild key.
        world: ClassicRank world identifier (normalized lowercase; defaults to `windia`).
        include_pending: Whether to include `waitlist_pending` rows alongside confirmed
            `waitlisted` rows.

    Returns:
        List of `WaitlistEntry` projections (without full JSONB payloads; only
        `character_snapshot.name` is extracted) ordered by `waitlist_position` ascending then `id`
        ascending.
    """
    return await handle_get_guild_waitlist_entries(
        server_id=server_id,
        normalized_guild_name=normalized_guild_name,
        world=world,
        include_pending=include_pending,
    )


async def get_guild_application_status_counts(
    *,
    server_id: int,
    normalized_guild_name: str,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> GuildApplicationStatusCounts:
    """Returns active application counts grouped by status for a single guild.

    Args:
        server_id: Discord server snowflake ID.
        normalized_guild_name: Guild name or case-insensitive NFC-normalized guild key.
        world: ClassicRank world identifier (normalized lowercase; defaults to `windia`).

    Returns:
        A `GuildApplicationStatusCounts` snapshot covering `draft`, `open`, `waitlist_pending`, and
        `waitlisted` rows (all zeros when none exist).
    """
    return await handle_get_guild_application_status_counts(
        server_id=server_id,
        normalized_guild_name=normalized_guild_name,
        world=world,
    )


async def get_server_active_application_counts(
    *,
    server_id: int,
) -> ServerActiveApplicationCounts:
    """Returns per-guild and total active application counts across a Discord server.

    Args:
        server_id: Discord server snowflake ID.

    Returns:
        A `ServerActiveApplicationCounts` snapshot containing a frozen per-guild counts map and
        exact summed server-wide totals across all active statuses.
    """
    return await handle_get_server_active_application_counts(server_id=server_id)


async def get_applications_pending_removal_card_cleanup(
    *,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[GuildApplication]:
    """Returns guild-removed applications awaiting card/archive cleanup.

    Args:
        server_id: Optional Discord server snowflake ID filter.
        limit: Optional maximum number of rows to return (must be positive when provided).

    Returns:
        List of `GuildApplication` rows with `removal_card_cleanup_pending = true`, ordered by `id`
        ascending.
    """
    return await handle_get_applications_pending_removal_card_cleanup(server_id=server_id, limit=limit)


async def get_applications_pending_removal_thread_cleanup(
    *,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    """Returns guild-removed applications awaiting thread notice cleanup.

    Args:
        server_id: Optional Discord server snowflake ID filter.
        limit: Optional maximum number of rows to return (must be positive when provided).

    Returns:
        List of lightweight `MaintenanceApplicationTarget` projections with
        `removal_thread_cleanup_pending = true`, ordered by `id` ascending.
    """
    return await handle_get_applications_pending_removal_thread_cleanup(server_id=server_id, limit=limit)


async def get_applications_pending_removal_waitlist_role_cleanup(
    *,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    """Returns guild-removed applications awaiting Waitlist Role cleanup.

    Args:
        server_id: Optional Discord server snowflake ID filter.
        limit: Optional maximum number of rows to return (must be positive when provided).

    Returns:
        List of lightweight `MaintenanceApplicationTarget` projections with
        `removal_waitlist_role_cleanup_pending = true`, ordered by `id` ascending.
    """
    return await handle_get_applications_pending_removal_waitlist_role_cleanup(server_id=server_id, limit=limit)


async def has_active_waitlist_with_role(
    *,
    server_id: int,
    applicant_user_id: int,
    role_id: int,
    exclude_application_id: int | None = None,
) -> bool:
    """Returns True if an applicant holds another confirmed `waitlisted` row with `role_id`.

    Args:
        server_id: Discord server snowflake ID.
        applicant_user_id: Applicant Discord user snowflake ID.
        role_id: Waitlist Role snowflake ID to match against `assigned_waitlist_role_id`.
        exclude_application_id: Optional application ID to exclude from the check.

    Returns:
        `True` when at least one matching confirmed `waitlisted` row exists, otherwise `False`.
    """
    return await handle_has_active_waitlist_with_role(
        server_id=server_id,
        applicant_user_id=applicant_user_id,
        role_id=role_id,
        exclude_application_id=exclude_application_id,
    )


async def get_active_applications_for_thread_health_check(
    *,
    null_thread_created_before: datetime,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    """Returns active applications requiring thread existence checks.

    Args:
        null_thread_created_before: Inclusive upper-bound UTC timestamp (naive datetimes treated as
            UTC) used to skip fresh non-waitlisted rows without a `thread_id` that are still inside
            the thread-creation grace window. Threadless `waitlisted` rows are always excluded.
        server_id: Optional Discord server snowflake ID filter.
        limit: Optional maximum number of rows to return (must be positive when provided).

    Returns:
        List of lightweight `MaintenanceApplicationTarget` projections ordered by `created_at`
        ascending then `id` ascending.
    """
    return await handle_get_active_applications_for_thread_health_check(
        null_thread_created_before=null_thread_created_before,
        server_id=server_id,
        limit=limit,
    )


async def get_expired_draft_applications(
    *,
    inactive_before: datetime,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    """Returns abandoned draft applications inactive at or before `inactive_before`.

    Args:
        inactive_before: Inclusive upper-bound UTC cutoff matched against `last_activity_at` (naive
            datetimes treated as UTC).
        server_id: Optional Discord server snowflake ID filter.
        limit: Optional maximum number of rows to return (must be positive when provided).

    Returns:
        List of lightweight `MaintenanceApplicationTarget` projections for `draft` rows ordered by
        `last_activity_at` ascending then `id` ascending.
    """
    return await handle_get_expired_draft_applications(
        inactive_before=inactive_before,
        server_id=server_id,
        limit=limit,
    )


async def get_expired_waitlist_pending_applications(
    *,
    offered_before: datetime,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    """Returns `waitlist_pending` applications offered at or before `offered_before` for expiry.

    Args:
        offered_before: Inclusive upper-bound UTC cutoff matched against `waitlist_offered_at`
            (naive datetimes treated as UTC).
        server_id: Optional Discord server snowflake ID filter.
        limit: Optional maximum number of rows to return (must be positive when provided).

    Returns:
        List of lightweight `MaintenanceApplicationTarget` projections for `waitlist_pending` rows
        ordered by `waitlist_offered_at` ascending then `id` ascending.
    """
    return await handle_get_expired_waitlist_pending_applications(
        offered_before=offered_before,
        server_id=server_id,
        limit=limit,
    )


async def get_waitlist_pending_applications_needing_reminder(
    *,
    offered_before: datetime,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    """Returns `waitlist_pending` applications due for their Day-5 reminder ping.

    Args:
        offered_before: Inclusive upper-bound UTC cutoff matched against `waitlist_offered_at`
            (naive datetimes treated as UTC).
        server_id: Optional Discord server snowflake ID filter.
        limit: Optional maximum number of rows to return (must be positive when provided).

    Returns:
        List of lightweight `MaintenanceApplicationTarget` projections for `waitlist_pending` rows
        where `waitlist_reminder_sent_at` is `NULL`, ordered by `waitlist_offered_at` ascending
        then `id` ascending.
    """
    return await handle_get_waitlist_pending_applications_needing_reminder(
        offered_before=offered_before,
        server_id=server_id,
        limit=limit,
    )


async def get_applications_due_for_keepalive(
    *,
    keepalive_before: datetime,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    """Returns `open` applications whose `last_keepalive_at` is at or before `keepalive_before`.

    Args:
        keepalive_before: Inclusive upper-bound UTC cutoff matched against non-null
            `last_keepalive_at` (naive datetimes treated as UTC).
        server_id: Optional Discord server snowflake ID filter.
        limit: Optional maximum number of rows to return (must be positive when provided).

    Returns:
        List of lightweight `MaintenanceApplicationTarget` projections for `open` rows ordered by
        `last_keepalive_at` ascending then `id` ascending.
    """
    return await handle_get_applications_due_for_keepalive(
        keepalive_before=keepalive_before,
        server_id=server_id,
        limit=limit,
    )


async def get_applications_due_for_thread_deletion(
    *,
    delete_before: datetime,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    """Returns waitlisted, accepted, or rejected applications whose open threads are due for deletion.

    Args:
        delete_before: Inclusive upper-bound UTC cutoff matched against `thread_delete_after`
            (naive datetimes treated as UTC).
        server_id: Optional Discord server snowflake ID filter.
        limit: Optional maximum number of rows to return (must be positive when provided).

    Returns:
        List of lightweight `MaintenanceApplicationTarget` projections for `waitlisted`,
        `accepted`, or `rejected` rows with non-null `thread_id`, non-null `thread_delete_after`,
        and null `thread_deleted_at`, ordered by `thread_delete_after` ascending then `id` ascending.
    """
    return await handle_get_applications_due_for_thread_deletion(
        delete_before=delete_before,
        server_id=server_id,
        limit=limit,
    )
