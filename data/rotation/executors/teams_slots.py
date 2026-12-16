from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import delete, exists, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from data.party.constants import PartyKind, PartyMembershipType
from data.party.models import Party, PartyLeader, PartyMember
from data.rotation.constants import MAX_ROTATION_TEAMS, MAX_TEAM_SLOTS, RotationStatus
from data.rotation.executors.common import (
    _escape_like_prefix,
    _rotation_team_count_subquery,
    _select_rotation_slot_summaries,
    _select_rotation_team_slots_checked,
    resolve_rotation_id,
)
from data.rotation.executors.rotations import select_rotation_summary
from data.rotation.models import Rotation, RotationSlot, RotationSlotPriority, RotationTeam
from data.rotation.types import (
    RotationSlotAutocompleteEntry,
    RotationSlotSummary,
    RotationTeamAutocompleteEntry,
    RotationTeamInspectorSnapshot,
)


async def select_rotation_teams(
    *,
    session: AsyncSession,
    rotation_id: UUID,
) -> list[RotationTeam]:
    """Selects all teams belonging to `rotation_id` ordered by `sort_order` and `id`.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Normalized rotation UUID primary key.

    Returns:
        Ordered list of `RotationTeam` ORM instances.
    """
    statement = (
        select(RotationTeam)
        .where(RotationTeam.rotation_id == rotation_id)
        .order_by(RotationTeam.sort_order.asc(), RotationTeam.id.asc())
    )
    result = await session.scalars(statement)
    return list(result.all())


async def select_rotation_team_slots(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    team_id: UUID,
    as_of_utc: datetime | None = None,
) -> list[RotationSlotSummary]:
    """Selects ordered `RotationSlotSummary` rows for a single team inside `rotation_id`.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Normalized rotation UUID primary key.
        team_id: Normalized team UUID primary key.
        as_of_utc: Optional UTC timestamp used to compute active shift holders when running.

    Returns:
        Ordered list of `RotationSlotSummary` rows for the requested team.
    """
    include_active = False
    if as_of_utc is not None:
        status_stmt = select(Rotation.status).where(Rotation.id == rotation_id)
        status = await session.scalar(status_stmt)
        include_active = status is RotationStatus.RUNNING

    return await _select_rotation_slot_summaries(
        session=session,
        rotation_id=rotation_id,
        team_id=team_id,
        include_active=include_active,
        as_of_utc=as_of_utc,
    )


async def select_rotation_team_inspector(
    *,
    session: AsyncSession,
    server_id: int,
    team_id: UUID,
    rotation_id: UUID | None = None,
    alias: str | None = None,
    channel_id: int | None = None,
    member_user_id: int | None = None,
    as_of_utc: datetime | None = None,
) -> RotationTeamInspectorSnapshot | None:
    """Loads a rotation summary and verified single-team slots inside one session.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.
        team_id: Target team UUID primary key to inspect.
        rotation_id: Rotation UUID primary key (provide one of `rotation_id`, `alias`, or `channel_id`).
        alias: Normalized rotation alias within `server_id`.
        channel_id: Bound Discord channel ID within `server_id`.
        member_user_id: Optional user ID to check for permanent roster membership.
        as_of_utc: Optional UTC timestamp used to compute active shift holders when running.

    Returns:
        A `RotationTeamInspectorSnapshot` (with `team=None` if the team is missing or was
        deleted concurrently), or `None` if the rotation does not exist.
    """
    # Step 1: Load the rotation summary first so we have metadata, leader IDs, and team counts.
    summary = await select_rotation_summary(
        session=session,
        server_id=server_id,
        rotation_id=rotation_id,
        alias=alias,
        channel_id=channel_id,
        member_user_id=member_user_id,
        as_of_utc=as_of_utc,
    )
    if summary is None:
        return None

    team_summary = next((item for item in summary.teams if item.team_id == team_id), None)
    if team_summary is None:
        return RotationTeamInspectorSnapshot(summary=summary, team=None, slots=())

    # Step 2: Reuse inline slots already loaded by select_rotation_summary when total_slots <= 25.
    if team_summary.slots:
        return RotationTeamInspectorSnapshot(
            summary=summary,
            team=team_summary,
            slots=team_summary.slots,
        )

    # Step 3: Load slots with an outer join from RotationTeam so deleted teams are distinguished
    # from valid 0-slot teams in a single SQL statement.
    include_active = summary.status is RotationStatus.RUNNING and as_of_utc is not None
    team_exists, slots = await _select_rotation_team_slots_checked(
        session=session,
        rotation_id=summary.rotation_id,
        team_id=team_summary.team_id,
        include_active=include_active,
        as_of_utc=as_of_utc,
    )
    if not team_exists:
        still_exists = await resolve_rotation_id(
            session=session,
            server_id=server_id,
            rotation_id=summary.rotation_id,
        )
        if still_exists is None:
            return None
        return RotationTeamInspectorSnapshot(
            summary=summary,
            team=None,
            slots=(),
            missing_team_name=team_summary.name,
        )

    # Step 4: If slot count changed concurrently on this team, refresh the summary snapshot.
    if len(slots) != team_summary.slot_count:
        refreshed_summary = await select_rotation_summary(
            session=session,
            server_id=server_id,
            rotation_id=summary.rotation_id,
            member_user_id=member_user_id,
            as_of_utc=as_of_utc,
        )
        if refreshed_summary is None:
            return None
        refreshed_team = next((item for item in refreshed_summary.teams if item.team_id == team_id), None)
        if refreshed_team is None:
            return RotationTeamInspectorSnapshot(
                summary=refreshed_summary,
                team=None,
                slots=(),
                missing_team_name=team_summary.name,
            )
        return RotationTeamInspectorSnapshot(
            summary=refreshed_summary,
            team=refreshed_team,
            slots=refreshed_team.slots if refreshed_team.slots else tuple(slots),
        )

    return RotationTeamInspectorSnapshot(
        summary=summary,
        team=team_summary,
        slots=tuple(slots),
    )


async def select_rotation_slots(
    *,
    session: AsyncSession,
    rotation_id: UUID,
) -> list[RotationTeam]:
    """Selects all teams in `rotation_id` with their `slots` and `priorities` eager-loaded.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Normalized rotation UUID primary key.

    Returns:
        Ordered list of `RotationTeam` ORM instances with `slots` and `priorities` loaded.
    """
    statement = (
        select(RotationTeam)
        .where(RotationTeam.rotation_id == rotation_id)
        .options(selectinload(RotationTeam.slots).selectinload(RotationSlot.priorities))
        .order_by(RotationTeam.sort_order.asc(), RotationTeam.id.asc())
        .execution_options(populate_existing=True)
    )
    result = await session.scalars(statement)
    return list(result.all())


async def select_rotation_slot(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    slot_id: UUID,
) -> RotationSlot | None:
    """Selects a single `RotationSlot` in `rotation_id` with its `team` and `priorities` eager-loaded.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Normalized rotation UUID primary key.
        slot_id: Normalized slot UUID primary key.

    Returns:
        The matching `RotationSlot` ORM instance, or `None` if missing.
    """
    statement = (
        select(RotationSlot)
        .where(RotationSlot.rotation_id == rotation_id, RotationSlot.id == slot_id)
        .options(
            selectinload(RotationSlot.team),
            selectinload(RotationSlot.priorities),
        )
        .execution_options(populate_existing=True)
    )
    return await session.scalar(statement)


def _bound_rotation_autocomplete_filters(
    *,
    server_id: int,
    channel_id: int,
    leader_user_id: int | None = None,
) -> list[Any]:
    """Builds shared channel-bound rotation filters with an optional PartyLeader membership check."""
    filters: list[Any] = [
        Party.server_id == server_id,
        Party.channel_id == channel_id,
        Party.channel_id.is_not(None),
        Party.party_kind == PartyKind.ROTATION,
    ]
    if leader_user_id is not None:
        # Restrict autocomplete results to rotations where the caller is an explicit PartyLeader.
        filters.append(
            exists().where(
                PartyLeader.party_id == Rotation.id,
                PartyLeader.user_id == leader_user_id,
            )
        )
    return filters


async def select_rotation_teams_autocomplete(
    *,
    session: AsyncSession,
    server_id: int,
    channel_id: int,
    query: str = "",
    limit: int = MAX_ROTATION_TEAMS,
    leader_user_id: int | None = None,
) -> list[RotationTeamAutocompleteEntry]:
    """Selects channel-scoped team autocomplete candidates matching `query` case-insensitively.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.
        channel_id: Bound Discord text channel or thread ID.
        query: Optional case-insensitive substring filter matched against team names.
        limit: Maximum number of entries to return.
        leader_user_id: Optional Discord user ID required to exist in `party_leaders` for the rotation.

    Returns:
        List of `RotationTeamAutocompleteEntry` records ordered by `sort_order` ascending.
    """
    if limit <= 0:
        return []
    statement = (
        select(
            RotationTeam.id.label("team_id"),
            RotationTeam.name.label("name"),
            RotationTeam.sort_order.label("sort_order"),
        )
        .join(Rotation, Rotation.id == RotationTeam.rotation_id)
        .join(Party, Party.id == Rotation.id)
        .where(
            *_bound_rotation_autocomplete_filters(
                server_id=server_id,
                channel_id=channel_id,
                leader_user_id=leader_user_id,
            )
        )
    )
    cleaned_query = query.strip()
    if cleaned_query:
        escaped = _escape_like_prefix(prefix=cleaned_query)
        statement = statement.where(RotationTeam.name.ilike(f"%{escaped}%", escape="\\"))
    statement = statement.order_by(RotationTeam.sort_order.asc(), RotationTeam.id.asc()).limit(limit)
    rows = (await session.execute(statement)).all()
    return [
        RotationTeamAutocompleteEntry(
            team_id=row.team_id,
            name=row.name,
            sort_order=int(row.sort_order),
        )
        for row in rows
    ]


async def select_rotation_slots_autocomplete(
    *,
    session: AsyncSession,
    server_id: int,
    channel_id: int,
    query: str = "",
    limit: int = MAX_TEAM_SLOTS,
    leader_user_id: int | None = None,
) -> tuple[int, list[RotationSlotAutocompleteEntry]]:
    """Selects channel-scoped slot autocomplete candidates and total team count for `(server_id, channel_id)`.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.
        channel_id: Bound Discord text channel or thread ID.
        query: Optional case-insensitive substring filter matched against team and slot names.
        limit: Maximum number of entries to return.
        leader_user_id: Optional Discord user ID required to exist in `party_leaders` for the rotation.

    Returns:
        Tuple of `(total_team_count, entries)` ordered by team and slot `sort_order` ascending.
    """
    if limit <= 0:
        return 0, []

    rotation_statement = (
        select(Rotation.id, _rotation_team_count_subquery().label("team_count"))
        .join(Party, Party.id == Rotation.id)
        .where(
            *_bound_rotation_autocomplete_filters(
                server_id=server_id,
                channel_id=channel_id,
                leader_user_id=leader_user_id,
            )
        )
    )
    rotation_row = (await session.execute(rotation_statement)).one_or_none()
    if rotation_row is None:
        return 0, []

    total_team_count = int(rotation_row.team_count or 0)
    if total_team_count == 0:
        return 0, []

    statement = (
        select(
            RotationSlot.id.label("slot_id"),
            RotationSlot.team_id.label("team_id"),
            RotationTeam.name.label("team_name"),
            RotationSlot.name.label("slot_name"),
            RotationTeam.sort_order.label("team_sort_order"),
            RotationSlot.sort_order.label("slot_sort_order"),
        )
        .join(RotationTeam, RotationTeam.id == RotationSlot.team_id)
        .where(RotationSlot.rotation_id == rotation_row.id)
    )
    cleaned_query = query.strip()
    if cleaned_query:
        escaped = _escape_like_prefix(prefix=cleaned_query)
        pattern = f"%{escaped}%"
        statement = statement.where(
            RotationSlot.name.ilike(pattern, escape="\\")
            | RotationTeam.name.ilike(pattern, escape="\\")
            | (RotationTeam.name + ":" + RotationSlot.name).ilike(pattern, escape="\\")
        )
    statement = statement.order_by(
        RotationTeam.sort_order.asc(),
        RotationTeam.id.asc(),
        RotationSlot.sort_order.asc(),
        RotationSlot.id.asc(),
    ).limit(limit)
    rows = (await session.execute(statement)).all()
    entries = [
        RotationSlotAutocompleteEntry(
            slot_id=row.slot_id,
            team_id=row.team_id,
            team_name=row.team_name,
            slot_name=row.slot_name,
            team_sort_order=int(row.team_sort_order),
            slot_sort_order=int(row.slot_sort_order),
        )
        for row in rows
    ]
    return total_team_count, entries


async def insert_rotation_team(
    *,
    session: AsyncSession,
    team: RotationTeam,
) -> RotationTeam:
    """Inserts a new `RotationTeam` row and flushes so its `IDENTITY` `sort_order` is populated.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        team: Constructed `RotationTeam` ORM instance to insert.

    Returns:
        The flushed `RotationTeam` instance.
    """
    session.add(team)
    await session.flush()
    return team


async def update_rotation_team_name(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    team_id: UUID,
    name: str,
    curr_time: datetime,
) -> bool:
    """Updates the display name and `updated_at` of one `RotationTeam` row.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        team_id: Normalized team UUID primary key.
        name: New single-line team display name.
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        `True` if a matching team row was updated, otherwise `False`.
    """
    statement = (
        update(RotationTeam)
        .where(RotationTeam.rotation_id == rotation_id, RotationTeam.id == team_id)
        .values(name=name, updated_at=curr_time)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return int(result.rowcount or 0) > 0


async def delete_rotation_team_row(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    team_id: UUID,
) -> bool:
    """Deletes one `RotationTeam` row (cascading to its slots, priorities, shifts, and fills).

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        team_id: Normalized team UUID primary key.

    Returns:
        `True` if a matching team row was deleted, otherwise `False`.
    """
    statement = (
        delete(RotationTeam)
        .where(RotationTeam.rotation_id == rotation_id, RotationTeam.id == team_id)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return int(result.rowcount or 0) > 0


async def insert_rotation_slot(
    *,
    session: AsyncSession,
    slot: RotationSlot,
) -> RotationSlot:
    """Inserts a new `RotationSlot` row and flushes so its `IDENTITY` `sort_order` is populated.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        slot: Constructed `RotationSlot` ORM instance to insert.

    Returns:
        The flushed `RotationSlot` instance.
    """
    session.add(slot)
    await session.flush()
    return slot


async def update_rotation_slot_name(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    slot_id: UUID,
    name: str,
    curr_time: datetime,
) -> bool:
    """Updates the display name and `updated_at` of one `RotationSlot` row.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        slot_id: Normalized slot UUID primary key.
        name: New single-line slot display name.
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        `True` if a matching slot row was updated, otherwise `False`.
    """
    statement = (
        update(RotationSlot)
        .where(RotationSlot.rotation_id == rotation_id, RotationSlot.id == slot_id)
        .values(name=name, updated_at=curr_time)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return int(result.rowcount or 0) > 0


async def delete_rotation_slot_row(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    slot_id: UUID,
) -> bool:
    """Deletes one `RotationSlot` row (cascading to its priorities, shifts, and fills).

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rotation_id: Normalized rotation UUID primary key.
        slot_id: Normalized slot UUID primary key.

    Returns:
        `True` if a matching slot row was deleted, otherwise `False`.
    """
    statement = (
        delete(RotationSlot)
        .where(RotationSlot.rotation_id == rotation_id, RotationSlot.id == slot_id)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return int(result.rowcount or 0) > 0


async def select_permanent_member_ids_in_set(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    user_ids: Sequence[int],
) -> set[int]:
    """Returns the subset of `user_ids` that are permanent roster members of `rotation_id`.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Normalized rotation UUID primary key.
        user_ids: Candidate Discord user IDs to check against the permanent roster.

    Returns:
        Set of user IDs from `user_ids` that are permanent members of `rotation_id`.
    """
    if not user_ids:
        return set()
    unique_user_ids = list(dict.fromkeys(user_ids))
    statement = select(PartyMember.user_id).where(
        PartyMember.party_id == rotation_id,
        PartyMember.membership_type == PartyMembershipType.PERMANENT,
        PartyMember.user_id.in_(unique_user_ids),
    )
    result = await session.scalars(statement)
    return {int(uid) for uid in result.all()}


async def replace_rotation_slot_priorities(
    *,
    session: AsyncSession,
    slot_id: UUID,
    user_ids: Sequence[int],
    curr_time: datetime,
) -> None:
    """Atomically replaces the priority pool for `slot_id`, preserving `added_at` for retained users.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        slot_id: Normalized slot UUID primary key.
        user_ids: Target priority member Discord user IDs (empty clears all priorities).
        curr_time: Current UTC timestamp written to `added_at` for newly added priority rows.

    Returns:
        `None`.
    """
    unique_user_ids = list(dict.fromkeys(user_ids))
    if not unique_user_ids:
        await session.execute(
            delete(RotationSlotPriority)
            .where(RotationSlotPriority.slot_id == slot_id)
            .execution_options(synchronize_session=False)
        )
        return

    # Remove deselected users first, then insert newly added users while keeping retained added_at values.
    await session.execute(
        delete(RotationSlotPriority)
        .where(
            RotationSlotPriority.slot_id == slot_id,
            RotationSlotPriority.user_id.notin_(unique_user_ids),
        )
        .execution_options(synchronize_session=False)
    )
    rows = [
        {
            "slot_id": slot_id,
            "user_id": uid,
            "added_at": curr_time,
        }
        for uid in unique_user_ids
    ]
    statement = (
        pg_insert(RotationSlotPriority)
        .values(rows)
        .on_conflict_do_nothing(index_elements=[RotationSlotPriority.slot_id, RotationSlotPriority.user_id])
    )
    await session.execute(statement)
