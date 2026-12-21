"""Shared mappers and query helpers for rotation v2 SQLAlchemy repositories."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.models import UTCDateTime
from data.common.validators import ensure_utc_datetime
from data.rotation_v2.errors import RotationNotFoundError
from data.rotation_v2.models import (
    Rotation,
    RotationBlock,
    RotationCheckin,
    RotationFillRequest,
    RotationLeader,
    RotationMember,
    RotationOptOut,
    RotationPlaytimeSession,
    RotationPlaytimeTotal,
    RotationSlot,
    RotationTeam,
)
from data.rotation_v2.types import (
    RotationBlockRecord,
    RotationCheckinRecord,
    RotationFillRequestRecord,
    RotationLeaderRecord,
    RotationMemberRecord,
    RotationOptOutRecord,
    RotationPlaytimeSessionRecord,
    RotationPlaytimeTotalRecord,
    RotationRecord,
    RotationSlotRecord,
    RotationTeamRecord,
)


def escape_like_pattern(*, value: str) -> str:
    """Escapes SQL `LIKE`/`ILIKE` wildcard characters so input matches literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def ensure_optional_utc(value: datetime | None) -> datetime | None:
    """Normalizes a nullable datetime to aware UTC while leaving `None` unchanged."""
    if value is None:
        return None
    return ensure_utc_datetime(value)


def to_rotation_record(row: Rotation) -> RotationRecord:
    """Maps a `Rotation` ORM row into a frozen `RotationRecord` DTO."""
    return RotationRecord(
        id=row.id,
        server_id=int(row.server_id),
        channel_id=int(row.channel_id),
        name=row.name,
        alias=row.alias,
        access=row.access,
        description=row.description,
        role_id=int(row.role_id) if row.role_id is not None else None,
        status=row.status,
        horizon_end_utc=ensure_optional_utc(row.horizon_end_utc),
        sticky_message_id=int(row.sticky_message_id) if row.sticky_message_id is not None else None,
        started_at=ensure_optional_utc(row.started_at),
        created_by=int(row.created_by),
        created_at=ensure_utc_datetime(row.created_at),
        updated_at=ensure_utc_datetime(row.updated_at),
    )


def to_leader_record(row: RotationLeader) -> RotationLeaderRecord:
    """Maps a `RotationLeader` ORM row into a frozen `RotationLeaderRecord` DTO."""
    return RotationLeaderRecord(
        rotation_id=row.rotation_id,
        user_id=int(row.user_id),
        promoted_at=ensure_utc_datetime(row.promoted_at),
        sort_order=int(row.sort_order),
    )


def to_member_record(row: RotationMember) -> RotationMemberRecord:
    """Maps a `RotationMember` ORM row into a frozen `RotationMemberRecord` DTO."""
    return RotationMemberRecord(
        rotation_id=row.rotation_id,
        user_id=int(row.user_id),
        joined_at=ensure_utc_datetime(row.joined_at),
        sort_order=int(row.sort_order),
    )


def to_team_record(row: RotationTeam) -> RotationTeamRecord:
    """Maps a `RotationTeam` ORM row into a frozen `RotationTeamRecord` DTO."""
    return RotationTeamRecord(
        id=row.id,
        rotation_id=row.rotation_id,
        name=row.name,
        sort_order=int(row.sort_order),
        created_at=ensure_utc_datetime(row.created_at),
        updated_at=ensure_utc_datetime(row.updated_at),
    )


def to_slot_record(
    row: RotationSlot,
    *,
    priority_user_ids: tuple[int, ...] | None = None,
) -> RotationSlotRecord:
    """Maps a `RotationSlot` ORM row into a frozen `RotationSlotRecord` DTO.

    Pass `priority_user_ids` explicitly (for example, `()` right after insert) to avoid
    touching the `lazy="raise"` `priorities` relationship when it was not eager-loaded.
    """
    resolved_priorities = (
        tuple(int(priority.user_id) for priority in row.priorities) if priority_user_ids is None else priority_user_ids
    )
    return RotationSlotRecord(
        id=row.id,
        rotation_id=row.rotation_id,
        team_id=row.team_id,
        name=row.name,
        sort_order=int(row.sort_order),
        seeded_user_id=int(row.seeded_user_id) if row.seeded_user_id is not None else None,
        seeded_block_count=int(row.seeded_block_count) if row.seeded_block_count is not None else None,
        priority_user_ids=resolved_priorities,
        created_at=ensure_utc_datetime(row.created_at),
        updated_at=ensure_utc_datetime(row.updated_at),
    )


def to_block_record(row: RotationBlock) -> RotationBlockRecord:
    """Maps a `RotationBlock` ORM row into a frozen `RotationBlockRecord` DTO."""
    return RotationBlockRecord(
        slot_id=row.slot_id,
        block_start_utc=ensure_utc_datetime(row.block_start_utc),
        rotation_id=row.rotation_id,
        server_id=int(row.server_id),
        user_id=int(row.user_id),
        source=row.source,
        state=row.state,
        starts_new_stint=bool(row.starts_new_stint),
        created_at=ensure_utc_datetime(row.created_at),
        updated_at=ensure_utc_datetime(row.updated_at),
    )


def to_checkin_record(row: RotationCheckin) -> RotationCheckinRecord:
    """Maps a `RotationCheckin` ORM row into a frozen `RotationCheckinRecord` DTO."""
    return RotationCheckinRecord(
        id=row.id,
        rotation_id=row.rotation_id,
        slot_id=row.slot_id,
        user_id=int(row.user_id),
        shift_start_utc=ensure_utc_datetime(row.shift_start_utc),
        shift_end_utc=ensure_utc_datetime(row.shift_end_utc),
        status=row.status,
        message_id=int(row.message_id) if row.message_id is not None else None,
        pinged_at=ensure_utc_datetime(row.pinged_at),
        deadline_at=ensure_utc_datetime(row.deadline_at),
        resolved_at=ensure_optional_utc(row.resolved_at),
        created_at=ensure_utc_datetime(row.created_at),
        updated_at=ensure_utc_datetime(row.updated_at),
    )


def to_fill_request_record(row: RotationFillRequest) -> RotationFillRequestRecord:
    """Maps a `RotationFillRequest` ORM row into a frozen `RotationFillRequestRecord` DTO."""
    return RotationFillRequestRecord(
        id=row.id,
        rotation_id=row.rotation_id,
        slot_id=row.slot_id,
        holder_user_id=int(row.holder_user_id) if row.holder_user_id is not None else None,
        requested_by_user_id=int(row.requested_by_user_id) if row.requested_by_user_id is not None else None,
        reason=row.reason,
        gap_start_utc=ensure_utc_datetime(row.gap_start_utc),
        gap_end_utc=ensure_utc_datetime(row.gap_end_utc),
        current_target_block_utc=ensure_utc_datetime(row.current_target_block_utc),
        status=row.status,
        pinged_user_ids=tuple(int(uid) for uid in row.pinged_user_ids),
        next_ping_at=ensure_optional_utc(row.next_ping_at),
        prompt_message_id=int(row.prompt_message_id) if row.prompt_message_id is not None else None,
        created_at=ensure_utc_datetime(row.created_at),
        updated_at=ensure_utc_datetime(row.updated_at),
    )


def to_opt_out_record(row: RotationOptOut) -> RotationOptOutRecord:
    """Maps a `RotationOptOut` ORM row into a frozen `RotationOptOutRecord` DTO."""
    return RotationOptOutRecord(
        rotation_id=row.rotation_id,
        user_id=int(row.user_id),
        block_start_utc=ensure_utc_datetime(row.block_start_utc),
        reason=row.reason,
        created_at=ensure_utc_datetime(row.created_at),
    )


def to_playtime_session_record(row: RotationPlaytimeSession) -> RotationPlaytimeSessionRecord:
    """Maps a `RotationPlaytimeSession` ORM row into a frozen `RotationPlaytimeSessionRecord` DTO."""
    return RotationPlaytimeSessionRecord(
        id=row.id,
        rotation_id=row.rotation_id,
        server_id=int(row.server_id),
        slot_id=row.slot_id,
        user_id=int(row.user_id),
        started_at=ensure_utc_datetime(row.started_at),
        ended_at=ensure_optional_utc(row.ended_at),
        end_reason=row.end_reason,
        created_at=ensure_utc_datetime(row.created_at),
    )


def to_playtime_total_record(row: RotationPlaytimeTotal) -> RotationPlaytimeTotalRecord:
    """Maps a `RotationPlaytimeTotal` ORM row into a frozen `RotationPlaytimeTotalRecord` DTO."""
    return RotationPlaytimeTotalRecord(
        rotation_id=row.rotation_id,
        user_id=int(row.user_id),
        total_seconds=int(row.total_seconds),
        updated_at=ensure_utc_datetime(row.updated_at),
    )


async def rotation_exists_in_server(
    *,
    session: AsyncSession,
    server_id: int,
    rotation_id: UUID,
) -> bool:
    """Returns True when `rotation_id` exists and belongs to `server_id`."""
    statement = (
        select(literal(1))
        .select_from(Rotation)
        .where(
            Rotation.id == rotation_id,
            Rotation.server_id == server_id,
        )
    )
    return (await session.scalar(statement)) is not None


async def require_rotation_exists(
    *,
    session: AsyncSession,
    rotation_id: UUID,
) -> None:
    """Raises `RotationNotFoundError` when `rotation_id` does not exist."""
    statement = select(literal(1)).select_from(Rotation).where(Rotation.id == rotation_id)
    if (await session.scalar(statement)) is None:
        raise RotationNotFoundError(rotation_id=rotation_id)


async def require_rotation_in_server(
    *,
    session: AsyncSession,
    server_id: int,
    rotation_id: UUID,
) -> None:
    """Raises `RotationNotFoundError` when `rotation_id` does not exist in `server_id`."""
    if not await rotation_exists_in_server(
        session=session,
        server_id=server_id,
        rotation_id=rotation_id,
    ):
        raise RotationNotFoundError(rotation_id=rotation_id)


async def select_rolling_playtime_seconds(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    window_start_utc: datetime,
    as_of_utc: datetime,
    user_ids: tuple[int, ...] | None = None,
) -> dict[int, int]:
    """Sums whole playtime seconds overlapping `[window_start_utc, as_of_utc)` per player."""
    window_start = ensure_utc_datetime(window_start_utc)
    as_of = ensure_utc_datetime(as_of_utc)
    # Short-circuit empty windows or explicit empty user filters without hitting the database.
    if as_of <= window_start or (user_ids is not None and not user_ids):
        return {}

    as_of_lit = literal(as_of, UTCDateTime())
    window_start_lit = literal(window_start, UTCDateTime())
    # Clamp each session stint to [window_start, as_of] so long or still-active stints only count overlap.
    effective_end = func.least(func.coalesce(RotationPlaytimeSession.ended_at, as_of_lit), as_of_lit)
    effective_start = func.greatest(RotationPlaytimeSession.started_at, window_start_lit)
    elapsed_expr = func.greatest(0, func.floor(func.extract("epoch", effective_end - effective_start)))

    predicates = [
        RotationPlaytimeSession.rotation_id == rotation_id,
        RotationPlaytimeSession.started_at < as_of,
        or_(RotationPlaytimeSession.ended_at.is_(None), RotationPlaytimeSession.ended_at > window_start),
    ]
    if user_ids is not None:
        predicates.append(RotationPlaytimeSession.user_id.in_(user_ids))

    statement = (
        select(
            RotationPlaytimeSession.user_id,
            func.sum(elapsed_expr).label("total_seconds"),
        )
        .where(*predicates)
        .group_by(RotationPlaytimeSession.user_id)
    )
    rows = (await session.execute(statement)).all()
    return {int(row.user_id): int(row.total_seconds) for row in rows if int(row.total_seconds or 0) > 0}
