"""Shared constants, value types, and SQL projection helpers for guild application lookup indexes."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from data.guild_applications.constants import (
    ACTIVE_GUILD_APPLICATION_STATUSES,
    GuildApplicationStatus,
)
from data.guild_applications.models import GuildApplication
from utils.validation import require_positive_int

_RESOLVED_THREAD_TRACKED_STATUSES: Final[tuple[GuildApplicationStatus, ...]] = (
    GuildApplicationStatus.ACCEPTED,
    GuildApplicationStatus.REJECTED,
)


@dataclass(frozen=True, slots=True, kw_only=True)
class TrackedApplicationThread:
    """Lightweight reverse lookup entry mapping a Discord thread ID to an application."""

    thread_id: int
    server_id: int
    application_id: int
    applicant_user_id: int

    def __post_init__(self) -> None:
        require_positive_int(value=self.thread_id, name="thread_id")
        require_positive_int(value=self.server_id, name="server_id")
        require_positive_int(value=self.application_id, name="application_id")
        require_positive_int(value=self.applicant_user_id, name="applicant_user_id")


@dataclass(frozen=True, slots=True, kw_only=True)
class TrackedApplicationIndexRow:
    """Lightweight projection row used to populate both guild application startup indexes."""

    application_id: int
    server_id: int
    applicant_user_id: int
    thread_id: int | None = None

    def __post_init__(self) -> None:
        require_positive_int(value=self.application_id, name="application_id")
        require_positive_int(value=self.server_id, name="server_id")
        require_positive_int(value=self.applicant_user_id, name="applicant_user_id")
        if self.thread_id is not None:
            require_positive_int(value=self.thread_id, name="thread_id")


def _indexed_applications_filter() -> ColumnElement[bool]:
    # Track all active applications plus 7-day accepted/rejected applications whose threads
    # have not yet been deleted, matching the partial index `ix_guild_apps_thread_delete_after`.
    return or_(
        GuildApplication.status.in_(ACTIVE_GUILD_APPLICATION_STATUSES),
        and_(
            GuildApplication.status.in_(_RESOLVED_THREAD_TRACKED_STATUSES),
            GuildApplication.thread_id.is_not(None),
            GuildApplication.thread_delete_after.is_not(None),
            GuildApplication.thread_deleted_at.is_(None),
        ),
    )


def rows_to_tracked_threads(
    *,
    rows: Sequence[TrackedApplicationIndexRow],
) -> tuple[TrackedApplicationThread, ...]:
    """Converts index projection rows that carry a `thread_id` into tracked thread entries."""
    return tuple(
        TrackedApplicationThread(
            thread_id=row.thread_id,
            server_id=row.server_id,
            application_id=row.application_id,
            applicant_user_id=row.applicant_user_id,
        )
        for row in rows
        if row.thread_id is not None
    )


async def select_indexed_applications(
    *,
    session: AsyncSession,
    server_id: int | None = None,
    require_thread_id: bool = False,
) -> tuple[TrackedApplicationIndexRow, ...]:
    """Queries lightweight projection rows for active and pending-cleanup resolved applications."""
    predicates: list[ColumnElement[bool]] = [_indexed_applications_filter()]
    if server_id is not None:
        predicates.append(GuildApplication.server_id == server_id)
    if require_thread_id:
        predicates.append(GuildApplication.thread_id.is_not(None))
    statement = select(
        GuildApplication.id,
        GuildApplication.server_id,
        GuildApplication.applicant_user_id,
        GuildApplication.thread_id,
    ).where(*predicates)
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
        _indexed_applications_filter(),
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
