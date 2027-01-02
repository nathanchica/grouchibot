"""Pure SQLAlchemy async query executors for guild applications."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import and_, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.sql import ColumnElement

from data.guild_applications.cache.index_common import (
    TrackedApplicationIndexRow,
    TrackedApplicationThread,
)
from data.guild_applications.models import (
    GuildApplication,
    ServerApplicationConfig,
    ServerApplicationGuild,
)
from domain.guild_applications.constants import (
    ACTIVE_GUILD_APPLICATION_STATUSES,
    RESOLVED_DECISION_GUILD_APPLICATION_STATUSES,
    THREAD_AUTO_DELETE_GUILD_APPLICATION_STATUSES,
    WAITLIST_GUILD_APPLICATION_STATUSES,
    GuildApplicationStatus,
)
from domain.guild_applications.models import (
    GuildApplicationKey,
    GuildApplicationStatusCounts,
    MaintenanceApplicationTarget,
    ServerActiveApplicationCounts,
    WaitlistEntry,
)


def _normalize_optional_character_name(raw_name: object) -> str | None:
    if not isinstance(raw_name, str):
        return None
    stripped = raw_name.strip()
    return stripped or None


def _build_status_counts(
    *,
    counts_by_status: Mapping[GuildApplicationStatus, int],
) -> GuildApplicationStatusCounts:
    return GuildApplicationStatusCounts(
        draft=counts_by_status.get(GuildApplicationStatus.DRAFT, 0),
        open=counts_by_status.get(GuildApplicationStatus.OPEN, 0),
        waitlist_pending=counts_by_status.get(GuildApplicationStatus.WAITLIST_PENDING, 0),
        waitlisted=counts_by_status.get(GuildApplicationStatus.WAITLISTED, 0),
    )


async def _select_maintenance_targets(
    *,
    session: AsyncSession,
    predicates: Sequence[ColumnElement[bool]],
    order_by: Sequence[ColumnElement[Any]],
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    # Project only lightweight scalar columns so maintenance sweeps avoid loading large JSONB snapshots.
    statement = (
        select(
            GuildApplication.id,
            GuildApplication.server_id,
            GuildApplication.guild_config_id,
            GuildApplication.world,
            GuildApplication.normalized_guild_name,
            GuildApplication.guild_name_snapshot,
            GuildApplication.applicant_user_id,
            GuildApplication.status,
            GuildApplication.thread_id,
            GuildApplication.prereqs_launcher_message_id,
            GuildApplication.questions_message_id,
            GuildApplication.edit_prompt_message_id,
            GuildApplication.thread_status_message_id,
            GuildApplication.waitlist_prompt_message_id,
            GuildApplication.card_channel_id,
            GuildApplication.card_message_id,
            GuildApplication.card_revision,
            GuildApplication.waitlist_position,
            GuildApplication.waitlist_offered_at,
            GuildApplication.waitlist_reminder_sent_at,
            GuildApplication.last_keepalive_at,
            GuildApplication.last_activity_at,
            GuildApplication.thread_delete_after,
            GuildApplication.removal_waitlist_role_id,
            GuildApplication.created_at,
        )
        .where(*predicates)
        .order_by(*order_by)
    )
    if limit is not None:
        statement = statement.limit(limit)

    result = await session.execute(statement)
    return [
        MaintenanceApplicationTarget(
            application_id=row.id,
            server_id=row.server_id,
            guild_config_id=row.guild_config_id,
            world=row.world,
            normalized_guild_name=row.normalized_guild_name,
            guild_name_snapshot=row.guild_name_snapshot,
            applicant_user_id=row.applicant_user_id,
            status=row.status,
            thread_id=row.thread_id,
            prereqs_launcher_message_id=row.prereqs_launcher_message_id,
            questions_message_id=row.questions_message_id,
            edit_prompt_message_id=row.edit_prompt_message_id,
            thread_status_message_id=row.thread_status_message_id,
            waitlist_prompt_message_id=row.waitlist_prompt_message_id,
            card_channel_id=row.card_channel_id,
            card_message_id=row.card_message_id,
            card_revision=row.card_revision,
            waitlist_position=row.waitlist_position,
            waitlist_offered_at=row.waitlist_offered_at,
            waitlist_reminder_sent_at=row.waitlist_reminder_sent_at,
            last_keepalive_at=row.last_keepalive_at,
            last_activity_at=row.last_activity_at,
            thread_delete_after=row.thread_delete_after,
            removal_waitlist_role_id=row.removal_waitlist_role_id,
            created_at=row.created_at,
        )
        for row in result.all()
    ]


def indexed_applications_filter() -> ColumnElement[bool]:
    """SQLAlchemy filter matching active applications and 7-day resolved rows with open threads."""
    # Track all active applications plus 7-day accepted/rejected applications whose threads
    # have not yet been deleted, matching the partial index `ix_guild_apps_thread_delete_after`.
    return or_(
        GuildApplication.status.in_(ACTIVE_GUILD_APPLICATION_STATUSES),
        and_(
            GuildApplication.status.in_(RESOLVED_DECISION_GUILD_APPLICATION_STATUSES),
            GuildApplication.thread_id.is_not(None),
            GuildApplication.thread_delete_after.is_not(None),
            GuildApplication.thread_deleted_at.is_(None),
        ),
    )


async def select_indexed_applications(
    *,
    session: AsyncSession,
    server_id: int | None = None,
    require_thread_id: bool = False,
) -> tuple[TrackedApplicationIndexRow, ...]:
    """Queries lightweight projection rows for active and pending-cleanup resolved applications."""
    predicates: list[ColumnElement[bool]] = [indexed_applications_filter()]
    if server_id is not None:
        predicates.append(GuildApplication.server_id == server_id)
    if require_thread_id:
        predicates.append(GuildApplication.thread_id.is_not(None))
    statement = (
        select(
            GuildApplication.id,
            GuildApplication.server_id,
            GuildApplication.applicant_user_id,
            GuildApplication.thread_id,
        )
        .where(*predicates)
        .order_by(GuildApplication.id.asc())
    )
    result = await session.execute(statement)
    return tuple(
        TrackedApplicationIndexRow(
            application_id=row.id,
            server_id=row.server_id,
            applicant_user_id=row.applicant_user_id,
            thread_id=row.thread_id,
        )
        for row in result.all()
    )


async def select_tracked_thread(
    *,
    session: AsyncSession,
    thread_id: int,
) -> TrackedApplicationThread | None:
    """Queries a single tracked thread entry matching `thread_id` if still within index scope."""
    statement = select(
        GuildApplication.id,
        GuildApplication.server_id,
        GuildApplication.applicant_user_id,
        GuildApplication.thread_id,
    ).where(
        GuildApplication.thread_id == thread_id,
        indexed_applications_filter(),
    )
    row = (await session.execute(statement)).one_or_none()
    if row is None or row.thread_id is None:
        return None
    return TrackedApplicationThread(
        thread_id=row.thread_id,
        server_id=row.server_id,
        application_id=row.id,
        applicant_user_id=row.applicant_user_id,
    )


async def select_all_application_configs(*, session: AsyncSession) -> list[ServerApplicationConfig]:
    """Selects all server application configs with guilds, roles, and questions eagerly loaded."""
    statement = (
        select(ServerApplicationConfig)
        .options(
            selectinload(ServerApplicationConfig.guilds).selectinload(ServerApplicationGuild.roles),
            selectinload(ServerApplicationConfig.guilds).selectinload(ServerApplicationGuild.questions),
        )
        .order_by(ServerApplicationConfig.server_id.asc())
        .execution_options(populate_existing=True)
    )
    result = await session.scalars(statement)
    return list(result.all())


async def select_application_config(
    *,
    session: AsyncSession,
    server_id: int,
    for_update: bool = False,
) -> ServerApplicationConfig | None:
    """Selects one server application config with nested guilds, roles, and questions loaded."""
    statement = (
        select(ServerApplicationConfig)
        .where(ServerApplicationConfig.server_id == server_id)
        .options(
            selectinload(ServerApplicationConfig.guilds).selectinload(ServerApplicationGuild.roles),
            selectinload(ServerApplicationConfig.guilds).selectinload(ServerApplicationGuild.questions),
        )
        .execution_options(populate_existing=True)
    )
    if for_update:
        statement = statement.with_for_update()
    return await session.scalar(statement)


async def select_application_guild_by_id(
    *,
    session: AsyncSession,
    server_id: int,
    guild_config_id: int,
    for_update: bool = False,
) -> ServerApplicationGuild | None:
    """Selects a single guild application config by surrogate ID scoped to `server_id`."""
    statement = (
        select(ServerApplicationGuild)
        .where(
            ServerApplicationGuild.id == guild_config_id,
            ServerApplicationGuild.server_id == server_id,
        )
        .options(
            selectinload(ServerApplicationGuild.roles),
            selectinload(ServerApplicationGuild.questions),
        )
        .execution_options(populate_existing=True)
    )
    if for_update:
        statement = statement.with_for_update()
    return await session.scalar(statement)


async def select_application_guild_by_key(
    *,
    session: AsyncSession,
    server_id: int,
    world: str,
    normalized_guild_name: str,
    for_update: bool = False,
) -> ServerApplicationGuild | None:
    """Selects a single guild application config by `(server_id, world, normalized_guild_name)`."""
    statement = (
        select(ServerApplicationGuild)
        .where(
            ServerApplicationGuild.server_id == server_id,
            ServerApplicationGuild.world == world,
            ServerApplicationGuild.normalized_guild_name == normalized_guild_name,
        )
        .options(
            selectinload(ServerApplicationGuild.roles),
            selectinload(ServerApplicationGuild.questions),
        )
        .execution_options(populate_existing=True)
    )
    if for_update:
        statement = statement.with_for_update()
    return await session.scalar(statement)


async def select_guild_application(
    *,
    session: AsyncSession,
    application_id: int,
    server_id: int | None = None,
    for_update: bool = False,
) -> GuildApplication | None:
    """Selects a single `GuildApplication` row by primary key (optionally guarded by `server_id`)."""
    predicates: list[ColumnElement[bool]] = [GuildApplication.id == application_id]
    if server_id is not None:
        predicates.append(GuildApplication.server_id == server_id)
    statement = select(GuildApplication).where(*predicates).execution_options(populate_existing=True)
    if for_update:
        statement = statement.with_for_update()
    return await session.scalar(statement)


async def select_guild_application_by_thread(
    *,
    session: AsyncSession,
    thread_id: int,
    server_id: int | None = None,
    for_update: bool = False,
) -> GuildApplication | None:
    """Selects a single `GuildApplication` row by Discord `thread_id` (optionally guarded by `server_id`)."""
    predicates: list[ColumnElement[bool]] = [GuildApplication.thread_id == thread_id]
    if server_id is not None:
        predicates.append(GuildApplication.server_id == server_id)
    statement = select(GuildApplication).where(*predicates).execution_options(populate_existing=True)
    if for_update:
        statement = statement.with_for_update()
    return await session.scalar(statement)


async def select_active_guild_application(
    *,
    session: AsyncSession,
    server_id: int,
    world: str,
    normalized_guild_name: str,
    applicant_user_id: int,
    for_update: bool = False,
) -> GuildApplication | None:
    """Selects the applicant's single active application for a guild (matching `uq_guild_apps_active_applicant`)."""
    statement = (
        select(GuildApplication)
        .where(
            GuildApplication.server_id == server_id,
            GuildApplication.world == world,
            GuildApplication.normalized_guild_name == normalized_guild_name,
            GuildApplication.applicant_user_id == applicant_user_id,
            GuildApplication.status.in_(ACTIVE_GUILD_APPLICATION_STATUSES),
        )
        .execution_options(populate_existing=True)
    )
    if for_update:
        statement = statement.with_for_update()
    return await session.scalar(statement)


async def select_resolved_applications_with_open_threads(
    *,
    session: AsyncSession,
    server_id: int,
    world: str,
    normalized_guild_name: str,
    applicant_user_id: int,
) -> list[GuildApplication]:
    """Selects accepted/rejected rows whose 7-day threads are still open, newest first."""
    statement = (
        select(GuildApplication)
        .where(
            GuildApplication.server_id == server_id,
            GuildApplication.world == world,
            GuildApplication.normalized_guild_name == normalized_guild_name,
            GuildApplication.applicant_user_id == applicant_user_id,
            GuildApplication.status.in_(RESOLVED_DECISION_GUILD_APPLICATION_STATUSES),
            GuildApplication.thread_id.is_not(None),
            GuildApplication.thread_delete_after.is_not(None),
            GuildApplication.thread_deleted_at.is_(None),
        )
        .order_by(GuildApplication.resolved_at.desc(), GuildApplication.id.desc())
        .execution_options(populate_existing=True)
    )
    result = await session.scalars(statement)
    return list(result.all())


async def select_indexed_applicant_application_ids(
    *,
    session: AsyncSession,
    server_id: int,
    applicant_user_id: int,
) -> frozenset[int]:
    """Selects IDs of all active and 7-day-resolved open-thread applications for an applicant."""
    statement = select(GuildApplication.id).where(
        GuildApplication.server_id == server_id,
        GuildApplication.applicant_user_id == applicant_user_id,
        indexed_applications_filter(),
    )
    rows = (await session.scalars(statement)).all()
    return frozenset(rows)


async def select_applicant_applications(
    *,
    session: AsyncSession,
    server_id: int,
    applicant_user_id: int,
    statuses: Sequence[GuildApplicationStatus] | None = None,
) -> list[GuildApplication]:
    """Selects an applicant's applications in a server, optionally filtered to `statuses`, oldest first."""
    if statuses is not None and not statuses:
        return []
    predicates: list[ColumnElement[bool]] = [
        GuildApplication.server_id == server_id,
        GuildApplication.applicant_user_id == applicant_user_id,
    ]
    if statuses is not None:
        predicates.append(GuildApplication.status.in_(statuses))
    statement = (
        select(GuildApplication)
        .where(*predicates)
        .order_by(GuildApplication.created_at.asc(), GuildApplication.id.asc())
        .execution_options(populate_existing=True)
    )
    result = await session.scalars(statement)
    return list(result.all())


async def select_applicant_indexed_applications(
    *,
    session: AsyncSession,
    server_id: int,
    applicant_user_id: int,
) -> list[GuildApplication]:
    """Selects all active and 7-day-resolved open-thread applications for an applicant, oldest first."""
    statement = (
        select(GuildApplication)
        .where(
            GuildApplication.server_id == server_id,
            GuildApplication.applicant_user_id == applicant_user_id,
            indexed_applications_filter(),
        )
        .order_by(GuildApplication.created_at.asc(), GuildApplication.id.asc())
        .execution_options(populate_existing=True)
    )
    result = await session.scalars(statement)
    return list(result.all())


async def select_guild_applications_by_status(
    *,
    session: AsyncSession,
    server_id: int,
    world: str,
    normalized_guild_name: str,
    statuses: Sequence[GuildApplicationStatus],
) -> list[GuildApplication]:
    """Selects all applications for one guild matching `statuses`, ordered oldest first."""
    if not statuses:
        return []
    statement = (
        select(GuildApplication)
        .where(
            GuildApplication.server_id == server_id,
            GuildApplication.world == world,
            GuildApplication.normalized_guild_name == normalized_guild_name,
            GuildApplication.status.in_(statuses),
        )
        .order_by(GuildApplication.created_at.asc(), GuildApplication.id.asc())
        .execution_options(populate_existing=True)
    )
    result = await session.scalars(statement)
    return list(result.all())


async def select_guild_waitlist_entries(
    *,
    session: AsyncSession,
    server_id: int,
    world: str,
    normalized_guild_name: str,
    include_pending: bool = True,
) -> list[WaitlistEntry]:
    """Selects ordered lightweight waitlist entries for the Waitlist Index Board or reorder math."""
    target_statuses: tuple[GuildApplicationStatus, ...] = (
        WAITLIST_GUILD_APPLICATION_STATUSES if include_pending else (GuildApplicationStatus.WAITLISTED,)
    )
    # Extract only character_snapshot.name in PostgreSQL to avoid shipping full ClassicRank JSON payloads.
    character_name_expr = func.jsonb_extract_path_text(GuildApplication.character_snapshot, "name").label(
        "character_name"
    )
    statement = (
        select(
            GuildApplication.id,
            GuildApplication.server_id,
            GuildApplication.world,
            GuildApplication.normalized_guild_name,
            GuildApplication.guild_name_snapshot,
            GuildApplication.applicant_user_id,
            GuildApplication.applicant_username_snapshot,
            GuildApplication.applicant_display_name_snapshot,
            character_name_expr,
            GuildApplication.preferred_name_snapshot,
            GuildApplication.status,
            GuildApplication.waitlist_position,
            GuildApplication.card_channel_id,
            GuildApplication.card_message_id,
            GuildApplication.thread_id,
            GuildApplication.thread_status_message_id,
            GuildApplication.waitlist_prompt_message_id,
            GuildApplication.waitlist_offered_at,
        )
        .where(
            GuildApplication.server_id == server_id,
            GuildApplication.world == world,
            GuildApplication.normalized_guild_name == normalized_guild_name,
            GuildApplication.status.in_(target_statuses),
            GuildApplication.waitlist_position.is_not(None),
        )
        .order_by(GuildApplication.waitlist_position.asc(), GuildApplication.id.asc())
    )
    result = await session.execute(statement)
    return [
        WaitlistEntry(
            application_id=row.id,
            server_id=row.server_id,
            world=row.world,
            normalized_guild_name=row.normalized_guild_name,
            guild_name_snapshot=row.guild_name_snapshot,
            applicant_user_id=row.applicant_user_id,
            applicant_username_snapshot=row.applicant_username_snapshot,
            applicant_display_name_snapshot=row.applicant_display_name_snapshot,
            character_name=_normalize_optional_character_name(row.character_name),
            preferred_name_snapshot=row.preferred_name_snapshot,
            status=row.status,
            waitlist_position=row.waitlist_position,
            card_channel_id=row.card_channel_id,
            card_message_id=row.card_message_id,
            thread_id=row.thread_id,
            thread_status_message_id=row.thread_status_message_id,
            waitlist_prompt_message_id=row.waitlist_prompt_message_id,
            waitlist_offered_at=row.waitlist_offered_at,
        )
        for row in result.all()
    ]


async def select_guild_application_status_counts(
    *,
    session: AsyncSession,
    server_id: int,
    world: str,
    normalized_guild_name: str,
) -> GuildApplicationStatusCounts:
    """Counts active applications grouped by status for a single guild."""
    statement = (
        select(
            GuildApplication.status,
            func.count().label("status_count"),
        )
        .where(
            GuildApplication.server_id == server_id,
            GuildApplication.world == world,
            GuildApplication.normalized_guild_name == normalized_guild_name,
            GuildApplication.status.in_(ACTIVE_GUILD_APPLICATION_STATUSES),
        )
        .group_by(GuildApplication.status)
    )
    result = await session.execute(statement)
    counts_by_status = {row.status: int(row.status_count) for row in result.all()}
    return _build_status_counts(counts_by_status=counts_by_status)


async def select_server_active_application_counts(
    *,
    session: AsyncSession,
    server_id: int,
) -> ServerActiveApplicationCounts:
    """Counts active applications grouped by guild and status across an entire server."""
    statement = (
        select(
            GuildApplication.world,
            GuildApplication.normalized_guild_name,
            GuildApplication.status,
            func.count().label("status_count"),
        )
        .where(
            GuildApplication.server_id == server_id,
            GuildApplication.status.in_(ACTIVE_GUILD_APPLICATION_STATUSES),
        )
        .group_by(
            GuildApplication.world,
            GuildApplication.normalized_guild_name,
            GuildApplication.status,
        )
    )
    result = await session.execute(statement)

    # Accumulate counts per (world, normalized_guild_name) and server-wide totals in one pass.
    grouped: dict[GuildApplicationKey, dict[GuildApplicationStatus, int]] = {}
    totals_by_status: dict[GuildApplicationStatus, int] = {}
    for row in result.all():
        key = GuildApplicationKey(world=row.world, normalized_guild_name=row.normalized_guild_name)
        count = int(row.status_count)
        guild_counts = grouped.setdefault(key, {})
        guild_counts[row.status] = guild_counts.get(row.status, 0) + count
        totals_by_status[row.status] = totals_by_status.get(row.status, 0) + count

    by_guild = {key: _build_status_counts(counts_by_status=counts) for key, counts in grouped.items()}
    return ServerActiveApplicationCounts(
        server_id=server_id,
        by_guild=by_guild,
        totals=_build_status_counts(counts_by_status=totals_by_status),
    )


async def select_applications_pending_removal_card_cleanup(
    *,
    session: AsyncSession,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[GuildApplication]:
    """Selects guild-removed rows awaiting archive/card cleanup, hitting `ix_guild_apps_removal_card_pending`."""
    # Use `== true()` rather than `IS true` so PostgreSQL folds the clause to a bare boolean Var
    # and matches the partial index predicate on `ix_guild_apps_removal_card_pending`.
    predicates: list[ColumnElement[bool]] = [GuildApplication.removal_card_cleanup_pending == true()]
    if server_id is not None:
        predicates.append(GuildApplication.server_id == server_id)
    statement = (
        select(GuildApplication)
        .where(*predicates)
        .order_by(GuildApplication.id.asc())
        .execution_options(populate_existing=True)
    )
    if limit is not None:
        statement = statement.limit(limit)
    result = await session.scalars(statement)
    return list(result.all())


async def select_applications_pending_removal_thread_cleanup(
    *,
    session: AsyncSession,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    """Selects guild-removed rows awaiting thread notice cleanup, hitting `ix_guild_apps_removal_thread_pending`."""
    # Use `== true()` rather than `IS true` so PostgreSQL folds the clause to a bare boolean Var
    # and matches the partial index predicate on `ix_guild_apps_removal_thread_pending`.
    predicates: list[ColumnElement[bool]] = [GuildApplication.removal_thread_cleanup_pending == true()]
    if server_id is not None:
        predicates.append(GuildApplication.server_id == server_id)
    return await _select_maintenance_targets(
        session=session,
        predicates=predicates,
        order_by=(GuildApplication.id.asc(),),
        limit=limit,
    )


async def select_applications_pending_removal_waitlist_role_cleanup(
    *,
    session: AsyncSession,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    """Selects guild-removed rows awaiting Waitlist Role cleanup, hitting `ix_guild_apps_removal_wl_role_pending`."""
    # Use `== true()` rather than `IS true` so PostgreSQL matches the partial index predicate.
    predicates: list[ColumnElement[bool]] = [GuildApplication.removal_waitlist_role_cleanup_pending == true()]
    if server_id is not None:
        predicates.append(GuildApplication.server_id == server_id)
    return await _select_maintenance_targets(
        session=session,
        predicates=predicates,
        order_by=(GuildApplication.id.asc(),),
        limit=limit,
    )


async def select_has_active_waitlist_with_role(
    *,
    session: AsyncSession,
    server_id: int,
    applicant_user_id: int,
    role_id: int,
    exclude_application_id: int | None = None,
) -> bool:
    """Returns True if the applicant holds another confirmed `waitlisted` row with `assigned_waitlist_role_id`."""
    predicates: list[ColumnElement[bool]] = [
        GuildApplication.server_id == server_id,
        GuildApplication.applicant_user_id == applicant_user_id,
        GuildApplication.status == GuildApplicationStatus.WAITLISTED,
        GuildApplication.assigned_waitlist_role_id == role_id,
    ]
    if exclude_application_id is not None:
        predicates.append(GuildApplication.id != exclude_application_id)
    statement = select(GuildApplication.id).where(*predicates).limit(1)
    return (await session.scalar(statement)) is not None


async def select_active_applications_for_thread_health_check(
    *,
    session: AsyncSession,
    null_thread_created_before: datetime,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    """Selects active applications whose threads need existence checks, sparing fresh rows in grace window."""
    # Skip threadless rows created within the grace window, and skip threadless waitlisted rows
    # because confirmed waitlisted applications do not require an open thread.
    predicates: list[ColumnElement[bool]] = [
        GuildApplication.status.in_(ACTIVE_GUILD_APPLICATION_STATUSES),
        or_(
            GuildApplication.thread_id.is_not(None),
            and_(
                GuildApplication.status != GuildApplicationStatus.WAITLISTED,
                GuildApplication.created_at <= null_thread_created_before,
            ),
        ),
    ]
    if server_id is not None:
        predicates.append(GuildApplication.server_id == server_id)
    return await _select_maintenance_targets(
        session=session,
        predicates=predicates,
        order_by=(GuildApplication.created_at.asc(), GuildApplication.id.asc()),
        limit=limit,
    )


async def select_expired_draft_applications(
    *,
    session: AsyncSession,
    inactive_before: datetime,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    """Selects abandoned draft applications inactive at or before `inactive_before`."""
    predicates: list[ColumnElement[bool]] = [
        GuildApplication.status == GuildApplicationStatus.DRAFT,
        GuildApplication.last_activity_at <= inactive_before,
    ]
    if server_id is not None:
        predicates.append(GuildApplication.server_id == server_id)
    return await _select_maintenance_targets(
        session=session,
        predicates=predicates,
        order_by=(GuildApplication.last_activity_at.asc(), GuildApplication.id.asc()),
        limit=limit,
    )


async def select_expired_waitlist_pending_applications(
    *,
    session: AsyncSession,
    offered_before: datetime,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    """Selects `waitlist_pending` applications offered at or before `offered_before` for expiry."""
    predicates: list[ColumnElement[bool]] = [
        GuildApplication.status == GuildApplicationStatus.WAITLIST_PENDING,
        GuildApplication.waitlist_offered_at <= offered_before,
    ]
    if server_id is not None:
        predicates.append(GuildApplication.server_id == server_id)
    return await _select_maintenance_targets(
        session=session,
        predicates=predicates,
        order_by=(GuildApplication.waitlist_offered_at.asc(), GuildApplication.id.asc()),
        limit=limit,
    )


async def select_waitlist_pending_applications_needing_reminder(
    *,
    session: AsyncSession,
    offered_before: datetime,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    """Selects `waitlist_pending` applications due for their Day-5 reminder ping."""
    predicates: list[ColumnElement[bool]] = [
        GuildApplication.status == GuildApplicationStatus.WAITLIST_PENDING,
        GuildApplication.waitlist_offered_at <= offered_before,
        GuildApplication.waitlist_reminder_sent_at.is_(None),
    ]
    if server_id is not None:
        predicates.append(GuildApplication.server_id == server_id)
    return await _select_maintenance_targets(
        session=session,
        predicates=predicates,
        order_by=(GuildApplication.waitlist_offered_at.asc(), GuildApplication.id.asc()),
        limit=limit,
    )


async def select_applications_due_for_keepalive(
    *,
    session: AsyncSession,
    keepalive_before: datetime,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    """Selects `open` applications whose `last_keepalive_at` is at or before `keepalive_before`."""
    predicates: list[ColumnElement[bool]] = [
        GuildApplication.status == GuildApplicationStatus.OPEN,
        GuildApplication.last_keepalive_at.is_not(None),
        GuildApplication.last_keepalive_at <= keepalive_before,
    ]
    if server_id is not None:
        predicates.append(GuildApplication.server_id == server_id)
    return await _select_maintenance_targets(
        session=session,
        predicates=predicates,
        order_by=(GuildApplication.last_keepalive_at.asc(), GuildApplication.id.asc()),
        limit=limit,
    )


async def select_applications_due_for_thread_deletion(
    *,
    session: AsyncSession,
    delete_before: datetime,
    server_id: int | None = None,
    limit: int | None = None,
) -> list[MaintenanceApplicationTarget]:
    """Selects waitlisted/accepted/rejected rows with open threads due for deletion at or before `delete_before`."""
    predicates: list[ColumnElement[bool]] = [
        GuildApplication.status.in_(THREAD_AUTO_DELETE_GUILD_APPLICATION_STATUSES),
        GuildApplication.thread_id.is_not(None),
        GuildApplication.thread_delete_after.is_not(None),
        GuildApplication.thread_delete_after <= delete_before,
        GuildApplication.thread_deleted_at.is_(None),
    ]
    if server_id is not None:
        predicates.append(GuildApplication.server_id == server_id)
    return await _select_maintenance_targets(
        session=session,
        predicates=predicates,
        order_by=(GuildApplication.thread_delete_after.asc(), GuildApplication.id.asc()),
        limit=limit,
    )
