"""Shared async-session mocks and ORM builders for rotation v2 repository tests."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from data.rotation_v2.constants import (
    RotationAccess,
    RotationBlockSource,
    RotationBlockState,
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationOptOutReason,
    RotationPlaytimeEndReason,
    RotationStatus,
)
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
    RotationSlotPriority,
    RotationTeam,
)
from tests.data.helpers import FakePGError


def utc(hour: int, minute: int = 0, second: int = 0, day: int = 20) -> datetime:
    return datetime(2026, 12, day, hour, minute, second, tzinfo=UTC)


def make_integrity_error(*, sqlstate: str, constraint_name: str | None = None) -> IntegrityError:
    return IntegrityError(
        statement="SQL",
        params={},
        orig=FakePGError(sqlstate=sqlstate, constraint_name=constraint_name),
    )


def make_mock_session() -> MagicMock:
    session = MagicMock(spec=AsyncSession)
    session.scalar = AsyncMock()
    session.scalars = AsyncMock()
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    session.close = AsyncMock()
    session.begin = AsyncMock()
    session.add = MagicMock()
    session.expunge = MagicMock()
    session.__contains__ = MagicMock(return_value=True)
    session.savepoint_entries = 0

    @asynccontextmanager
    async def _begin_nested():
        session.savepoint_entries += 1
        yield MagicMock()

    session.begin_nested = MagicMock(side_effect=_begin_nested)
    return session


def make_result(*, rowcount: int = 0, one_or_none=None, all_rows=None) -> MagicMock:
    result = MagicMock()
    result.rowcount = rowcount
    result.one_or_none.return_value = one_or_none
    result.all.return_value = [] if all_rows is None else list(all_rows)
    return result


def make_rotation(
    *,
    rotation_id: UUID | None = None,
    server_id: int = 100,
    channel_id: int = 200,
    alias: str = "main",
    status: RotationStatus = RotationStatus.STOPPED,
    horizon_end_utc: datetime | None = None,
    started_at: datetime | None = None,
    sticky_message_id: int | None = None,
    role_id: int | None = None,
) -> Rotation:
    now = utc(6, 0)
    return Rotation(
        id=rotation_id or uuid4(),
        server_id=server_id,
        channel_id=channel_id,
        name="Main Rotation",
        alias=alias,
        access=RotationAccess.PUBLIC,
        description=None,
        role_id=role_id,
        status=status,
        horizon_end_utc=(
            horizon_end_utc
            if horizon_end_utc is not None
            else (utc(22, 0) if status is RotationStatus.RUNNING else None)
        ),
        sticky_message_id=sticky_message_id,
        started_at=(started_at if started_at is not None else (now if status is RotationStatus.RUNNING else None)),
        created_by=1,
        created_at=now,
        updated_at=now,
    )


def make_leader(*, rotation_id: UUID, user_id: int = 10, sort_order: int = 1) -> RotationLeader:
    return RotationLeader(
        rotation_id=rotation_id,
        user_id=user_id,
        promoted_at=utc(6, 0),
        sort_order=sort_order,
    )


def make_member(*, rotation_id: UUID, user_id: int = 20, sort_order: int = 1) -> RotationMember:
    return RotationMember(
        rotation_id=rotation_id,
        user_id=user_id,
        joined_at=utc(6, 0),
        sort_order=sort_order,
    )


def make_team(*, rotation_id: UUID, team_id: UUID | None = None, name: str = "Team 1", sort_order: int = 1):
    now = utc(6, 0)
    return RotationTeam(
        id=team_id or uuid4(),
        rotation_id=rotation_id,
        name=name,
        sort_order=sort_order,
        created_at=now,
        updated_at=now,
    )


def make_slot(
    *,
    rotation_id: UUID,
    team_id: UUID,
    slot_id: UUID | None = None,
    name: str = "Top",
    sort_order: int = 1,
    seeded_user_id: int | None = None,
    seeded_block_count: int | None = None,
    priority_user_ids: tuple[int, ...] = (),
) -> RotationSlot:
    now = utc(6, 0)
    resolved_slot_id = slot_id or uuid4()
    slot = RotationSlot(
        id=resolved_slot_id,
        rotation_id=rotation_id,
        team_id=team_id,
        name=name,
        sort_order=sort_order,
        seeded_user_id=seeded_user_id,
        seeded_block_count=seeded_block_count,
        created_at=now,
        updated_at=now,
    )
    slot.priorities = [
        RotationSlotPriority(
            slot_id=resolved_slot_id,
            user_id=uid,
            rotation_id=rotation_id,
            added_at=now,
        )
        for uid in priority_user_ids
    ]
    return slot


def make_block(
    *,
    rotation_id: UUID,
    slot_id: UUID,
    block_start_utc: datetime | None = None,
    server_id: int = 100,
    user_id: int = 20,
    source: RotationBlockSource = RotationBlockSource.AUTO,
    state: RotationBlockState = RotationBlockState.UNCONFIRMED,
    starts_new_stint: bool = False,
) -> RotationBlock:
    now = utc(6, 0)
    return RotationBlock(
        slot_id=slot_id,
        block_start_utc=block_start_utc or utc(7, 0),
        rotation_id=rotation_id,
        server_id=server_id,
        user_id=user_id,
        source=source,
        state=state,
        starts_new_stint=starts_new_stint,
        created_at=now,
        updated_at=now,
    )


def make_checkin(
    *,
    rotation_id: UUID,
    slot_id: UUID,
    checkin_id: UUID | None = None,
    user_id: int = 20,
    status: RotationCheckinStatus = RotationCheckinStatus.PINGED,
    resolved_at: datetime | None = None,
) -> RotationCheckin:
    return RotationCheckin(
        id=checkin_id or uuid4(),
        rotation_id=rotation_id,
        slot_id=slot_id,
        user_id=user_id,
        shift_start_utc=utc(7, 0),
        shift_end_utc=utc(9, 0),
        status=status,
        message_id=500,
        pinged_at=utc(6, 45),
        deadline_at=utc(6, 55),
        resolved_at=resolved_at,
        created_at=utc(6, 45),
        updated_at=utc(6, 45),
    )


def make_fill_request(
    *,
    rotation_id: UUID,
    slot_id: UUID,
    fill_request_id: UUID | None = None,
    status: RotationFillStatus = RotationFillStatus.ACTIVE,
    holder_user_id: int | None = 20,
    next_ping_at: datetime | None = None,
) -> RotationFillRequest:
    now = utc(6, 0)
    return RotationFillRequest(
        id=fill_request_id or uuid4(),
        rotation_id=rotation_id,
        slot_id=slot_id,
        holder_user_id=holder_user_id,
        requested_by_user_id=20,
        reason=RotationFillReason.COVER_REQUESTED,
        gap_start_utc=utc(6, 0),
        gap_end_utc=utc(8, 0),
        current_target_block_utc=utc(6, 0),
        status=status,
        pinged_user_ids=[30, 31],
        next_ping_at=next_ping_at,
        prompt_message_id=700,
        created_at=now,
        updated_at=now,
    )


def make_opt_out(*, rotation_id: UUID, user_id: int = 20, block_start_utc: datetime | None = None) -> RotationOptOut:
    return RotationOptOut(
        rotation_id=rotation_id,
        user_id=user_id,
        block_start_utc=block_start_utc or utc(7, 0),
        reason=RotationOptOutReason.COVER_REQUESTED,
        created_at=utc(6, 0),
    )


def make_playtime_session(
    *,
    rotation_id: UUID,
    slot_id: UUID | None,
    session_id: UUID | None = None,
    server_id: int = 100,
    user_id: int = 20,
    started_at: datetime | None = None,
    ended_at: datetime | None = None,
    end_reason: RotationPlaytimeEndReason | None = None,
) -> RotationPlaytimeSession:
    resolved_start = started_at or utc(6, 0)
    return RotationPlaytimeSession(
        id=session_id or uuid4(),
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        user_id=user_id,
        started_at=resolved_start,
        ended_at=ended_at,
        end_reason=end_reason,
        created_at=resolved_start,
    )


def make_playtime_total(
    *,
    rotation_id: UUID,
    user_id: int = 20,
    total_seconds: int = 3600,
) -> RotationPlaytimeTotal:
    return RotationPlaytimeTotal(
        rotation_id=rotation_id,
        user_id=user_id,
        total_seconds=total_seconds,
        updated_at=utc(7, 0),
    )
