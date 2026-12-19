from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, Select, delete, exists, func, literal, select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from data.common.validators import ensure_utc_datetime
from data.party.constants import PartyMembershipType
from data.party.models import Party, PartyMember
from data.rotation.constants import (
    ROTATION_CHECKIN_GRACE_MINUTES,
    ROTATION_CHECKIN_LEAD_MINUTES,
    ROTATION_HORIZON_REPLENISH_THRESHOLD_HOURS,
    ROTATION_NOSHOW_AUTOVACATE_MINUTES,
    ROTATION_SHIFT_RETENTION_DAYS,
    ROTATION_TERMINAL_FILL_RETENTION_HOURS,
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationStatus,
)
from data.rotation.models import (
    Rotation,
    RotationFillRequest,
    RotationOptOut,
    RotationShift,
    RotationSlot,
    RotationTeam,
)
from data.rotation.types import (
    ActiveRosterCharacterRef,
    ExpiredFillPromptRef,
    RotationHistoricalPruneResult,
    RotationSchedulerDueFillRequest,
    RotationSchedulerDueShift,
    RotationSchedulerHorizonCandidate,
    RotationStickySnapshot,
)
from data.user_characters.models import UserCharacter

_CHECKIN_LEAD_DELTA = timedelta(minutes=ROTATION_CHECKIN_LEAD_MINUTES)
_CHECKIN_GRACE_DELTA = timedelta(minutes=ROTATION_CHECKIN_GRACE_MINUTES)
_NOSHOW_AUTOVACATE_DELTA = timedelta(minutes=ROTATION_NOSHOW_AUTOVACATE_MINUTES)
_HORIZON_REPLENISH_THRESHOLD_DELTA = timedelta(hours=ROTATION_HORIZON_REPLENISH_THRESHOLD_HOURS)
_SHIFT_PRUNE_RETENTION = timedelta(days=ROTATION_SHIFT_RETENTION_DAYS)
_FILL_PRUNE_RETENTION = timedelta(hours=ROTATION_TERMINAL_FILL_RETENTION_HOURS)


def _checkin_escalation_due_expr() -> ColumnElement[datetime]:
    """Builds the SQL expression for grace-aware unconfirmed check-in escalation due time."""
    # Bind the grace delta as a PostgreSQL INTERVAL because UTCDateTime columns reject raw timedelta binds.
    grace_interval = literal(_CHECKIN_GRACE_DELTA, postgresql.INTERVAL())
    return func.greatest(
        RotationShift.start_utc - grace_interval,
        func.least(RotationShift.checkin_pinged_at + grace_interval, RotationShift.start_utc),
    )


def _base_due_shift_select(*extra_columns: Any) -> Select[Any]:
    """Builds the shared 5-table join for scheduler shift selectors."""
    return (
        select(
            RotationShift,
            Party.channel_id,
            Party.alias,
            RotationTeam.id.label("team_id"),
            RotationTeam.name.label("team_name"),
            RotationSlot.name.label("slot_name"),
            *extra_columns,
        )
        .join(Rotation, Rotation.id == RotationShift.rotation_id)
        .join(Party, Party.id == Rotation.id)
        .join(RotationSlot, RotationSlot.id == RotationShift.slot_id)
        .join(RotationTeam, RotationTeam.id == RotationSlot.team_id)
    )


def _build_due_shift_dto(row: Any) -> RotationSchedulerDueShift:
    """Maps a joined shift/rotation/party/slot/team row into `RotationSchedulerDueShift`."""
    shift: RotationShift = row.RotationShift
    return RotationSchedulerDueShift(
        shift_id=shift.id,
        rotation_id=shift.rotation_id,
        server_id=int(shift.server_id),
        channel_id=int(row.channel_id),
        alias=row.alias,
        team_id=row.team_id,
        team_name=row.team_name,
        slot_id=shift.slot_id,
        slot_name=row.slot_name,
        user_id=int(shift.user_id),
        start_utc=shift.start_utc,
        end_utc=shift.end_utc,
        checkin_status=shift.checkin_status,
        checkin_pinged_at=shift.checkin_pinged_at,
        checkin_message_id=int(shift.checkin_message_id) if shift.checkin_message_id is not None else None,
        fill_request_id=getattr(row, "fill_request_id", None),
        fill_reason=getattr(row, "fill_reason", None),
    )


def _base_running_rotation_candidate_select() -> Select[Any]:
    """Builds the shared select for running rotations with channel and sticky metadata."""
    return (
        select(
            Rotation.id,
            Rotation.server_id,
            Party.channel_id,
            Party.alias,
            Rotation.horizon_end_utc,
            Rotation.sticky_message_id,
        )
        .join(Party, Party.id == Rotation.id)
        .where(
            Rotation.status == RotationStatus.RUNNING,
            Rotation.horizon_end_utc.is_not(None),
        )
    )


def _build_horizon_candidate_dto(row: Any) -> RotationSchedulerHorizonCandidate:
    """Maps a running rotation metadata row into `RotationSchedulerHorizonCandidate`."""
    return RotationSchedulerHorizonCandidate(
        rotation_id=row.id,
        server_id=int(row.server_id),
        channel_id=int(row.channel_id),
        alias=row.alias,
        horizon_end_utc=row.horizon_end_utc,
        sticky_message_id=int(row.sticky_message_id) if row.sticky_message_id is not None else None,
    )


def _resolve_earliest_wake(candidates: Iterable[tuple[datetime | None, timedelta]]) -> datetime | None:
    """Normalizes non-null wake timestamps, applies fixed offsets in Python, and returns the minimum."""
    resolved = [ensure_utc_datetime(raw_ts) + offset for raw_ts, offset in candidates if raw_ts is not None]
    if not resolved:
        return None
    return min(resolved)


async def select_next_rotation_wake_utc(
    *,
    session: AsyncSession,
    curr_time: datetime,
) -> datetime | None:
    """Computes the earliest future scheduler wake timestamp across all running rotations.

    Args:
        session: Active SQLAlchemy async session.
        curr_time: Current UTC timestamp used as the baseline for wake calculations.

    Returns:
        Earliest UTC wake timestamp across all 6 scheduler wake categories, or `None`
        when no running rotations have pending wakes.
    """
    normalized_now = ensure_utc_datetime(curr_time)
    imminent_cutoff = normalized_now + _CHECKIN_LEAD_DELTA
    escalation_due_expr = _checkin_escalation_due_expr()

    # Category 1: T-15m handover check-in pings (subtract lead delta in Python to keep SQL bind types clean).
    checkin_wake = (
        select(func.min(RotationShift.start_utc))
        .select_from(RotationShift)
        .join(Rotation, Rotation.id == RotationShift.rotation_id)
        .where(
            Rotation.status == RotationStatus.RUNNING,
            RotationShift.checkin_status == RotationCheckinStatus.PENDING,
            RotationShift.start_utc > normalized_now,
        )
        .scalar_subquery()
    )

    # Category 2: Grace-aware unconfirmed check-in escalation (`max(start - 5m, min(pinged_at + 5m, start))`).
    escalation_wake = (
        select(func.min(escalation_due_expr))
        .select_from(RotationShift)
        .join(Rotation, Rotation.id == RotationShift.rotation_id)
        .where(
            Rotation.status == RotationStatus.RUNNING,
            RotationShift.checkin_status == RotationCheckinStatus.PINGED,
            RotationShift.checkin_pinged_at.is_not(None),
            RotationShift.end_utc > normalized_now,
        )
        .scalar_subquery()
    )

    # Category 3: T+15m no-show auto-vacate for `seeking_fill` shifts backed by `checkin_unconfirmed`.
    noshow_wake = (
        select(func.min(RotationShift.start_utc))
        .select_from(RotationShift)
        .join(Rotation, Rotation.id == RotationShift.rotation_id)
        .join(
            RotationFillRequest,
            (RotationFillRequest.shift_id == RotationShift.id)
            & (RotationFillRequest.status == RotationFillStatus.ACTIVE)
            & (RotationFillRequest.reason == RotationFillReason.CHECKIN_UNCONFIRMED),
        )
        .where(
            Rotation.status == RotationStatus.RUNNING,
            RotationShift.checkin_status == RotationCheckinStatus.SEEKING_FILL,
            RotationShift.end_utc > normalized_now,
        )
        .scalar_subquery()
    )

    # Category 4: 5-minute fill escalation batches.
    fill_batch_wake = (
        select(func.min(RotationFillRequest.next_escalation_at))
        .select_from(RotationFillRequest)
        .join(Rotation, Rotation.id == RotationFillRequest.rotation_id)
        .where(
            Rotation.status == RotationStatus.RUNNING,
            RotationFillRequest.status == RotationFillStatus.ACTIVE,
            RotationFillRequest.next_escalation_at.is_not(None),
            RotationFillRequest.gap_end_utc > normalized_now,
        )
        .scalar_subquery()
    )

    # Category 5: Shift start/end boundaries, active fill expirations (including past-due), and horizon replenishment.
    shift_start_wake = (
        select(func.min(RotationShift.start_utc))
        .select_from(RotationShift)
        .join(Rotation, Rotation.id == RotationShift.rotation_id)
        .where(
            Rotation.status == RotationStatus.RUNNING,
            RotationShift.start_utc > normalized_now,
        )
        .scalar_subquery()
    )
    shift_end_wake = (
        select(func.min(RotationShift.end_utc))
        .select_from(RotationShift)
        .join(Rotation, Rotation.id == RotationShift.rotation_id)
        .where(
            Rotation.status == RotationStatus.RUNNING,
            RotationShift.end_utc > normalized_now,
        )
        .scalar_subquery()
    )
    fill_end_wake = (
        select(func.min(RotationFillRequest.gap_end_utc))
        .select_from(RotationFillRequest)
        .join(Rotation, Rotation.id == RotationFillRequest.rotation_id)
        .where(
            Rotation.status == RotationStatus.RUNNING,
            RotationFillRequest.status == RotationFillStatus.ACTIVE,
        )
        .scalar_subquery()
    )
    horizon_wake = (
        select(func.min(Rotation.horizon_end_utc))
        .select_from(Rotation)
        .where(
            Rotation.status == RotationStatus.RUNNING,
            Rotation.horizon_end_utc.is_not(None),
        )
        .scalar_subquery()
    )

    # Category 6: Imminent open-gap sticky wake (`MIN(G) - 15m` for future uncovered slot ends).
    shift_alias = aliased(RotationShift)
    next_shift_alias = aliased(RotationShift)
    has_adjacent_next_shift = exists(
        select(1).where(
            next_shift_alias.slot_id == shift_alias.slot_id,
            next_shift_alias.start_utc <= shift_alias.end_utc,
            next_shift_alias.end_utc > shift_alias.end_utc,
        )
    )
    open_gap_wake = (
        select(func.min(shift_alias.end_utc))
        .select_from(shift_alias)
        .join(Rotation, Rotation.id == shift_alias.rotation_id)
        .where(
            Rotation.status == RotationStatus.RUNNING,
            Rotation.horizon_end_utc.is_not(None),
            shift_alias.end_utc > imminent_cutoff,
            shift_alias.end_utc < Rotation.horizon_end_utc,
            ~has_adjacent_next_shift,
        )
        .scalar_subquery()
    )

    statement = select(
        checkin_wake,
        escalation_wake,
        noshow_wake,
        fill_batch_wake,
        shift_start_wake,
        shift_end_wake,
        fill_end_wake,
        horizon_wake,
        open_gap_wake,
    )
    row = (await session.execute(statement)).one()
    offsets = (
        -_CHECKIN_LEAD_DELTA,
        timedelta(0),
        _NOSHOW_AUTOVACATE_DELTA,
        timedelta(0),
        timedelta(0),
        timedelta(0),
        timedelta(0),
        -_HORIZON_REPLENISH_THRESHOLD_DELTA,
        -_CHECKIN_LEAD_DELTA,
    )
    return _resolve_earliest_wake(zip(row, offsets, strict=True))


async def select_due_checkin_shifts(
    *,
    session: AsyncSession,
    curr_time: datetime,
) -> list[RotationSchedulerDueShift]:
    """Selects pending shifts within 15 minutes of start on running rotations.

    Args:
        session: Active SQLAlchemy async session.
        curr_time: Current UTC timestamp.

    Returns:
        List of `RotationSchedulerDueShift` entries ordered by `start_utc` and `shift_id`.
    """
    normalized_now = ensure_utc_datetime(curr_time)
    checkin_cutoff = normalized_now + _CHECKIN_LEAD_DELTA
    statement = (
        _base_due_shift_select()
        .where(
            Rotation.status == RotationStatus.RUNNING,
            RotationShift.checkin_status == RotationCheckinStatus.PENDING,
            RotationShift.start_utc <= checkin_cutoff,
            RotationShift.start_utc > normalized_now,
        )
        .order_by(RotationShift.start_utc.asc(), RotationShift.id.asc())
        .execution_options(populate_existing=True)
    )
    rows = (await session.execute(statement)).all()
    return [_build_due_shift_dto(row) for row in rows]


async def select_due_unconfirmed_checkin_shifts(
    *,
    session: AsyncSession,
    curr_time: datetime,
) -> list[RotationSchedulerDueShift]:
    """Selects pinged shifts whose grace-aware confirmation deadline has arrived.

    Args:
        session: Active SQLAlchemy async session.
        curr_time: Current UTC timestamp.

    Returns:
        List of `RotationSchedulerDueShift` entries ordered by `start_utc` and `shift_id`.
    """
    normalized_now = ensure_utc_datetime(curr_time)
    grace_due_expr = _checkin_escalation_due_expr()
    statement = (
        _base_due_shift_select()
        .where(
            Rotation.status == RotationStatus.RUNNING,
            RotationShift.checkin_status == RotationCheckinStatus.PINGED,
            RotationShift.checkin_pinged_at.is_not(None),
            RotationShift.end_utc > normalized_now,
            grace_due_expr <= normalized_now,
        )
        .order_by(RotationShift.start_utc.asc(), RotationShift.id.asc())
        .execution_options(populate_existing=True)
    )
    rows = (await session.execute(statement)).all()
    return [_build_due_shift_dto(row) for row in rows]


async def select_due_noshow_seeking_fill_shifts(
    *,
    session: AsyncSession,
    curr_time: datetime,
) -> list[RotationSchedulerDueShift]:
    """Selects `seeking_fill` shifts past T+15m whose active fill reason is `checkin_unconfirmed`.

    Args:
        session: Active SQLAlchemy async session.
        curr_time: Current UTC timestamp.

    Returns:
        List of `RotationSchedulerDueShift` entries with `fill_request_id` and `fill_reason`
        populated, ordered by `start_utc` and `shift_id`.
    """
    normalized_now = ensure_utc_datetime(curr_time)
    noshow_start_cutoff = normalized_now - _NOSHOW_AUTOVACATE_DELTA
    statement = (
        _base_due_shift_select(
            RotationFillRequest.id.label("fill_request_id"),
            RotationFillRequest.reason.label("fill_reason"),
        )
        .join(
            RotationFillRequest,
            (RotationFillRequest.shift_id == RotationShift.id)
            & (RotationFillRequest.status == RotationFillStatus.ACTIVE)
            & (RotationFillRequest.reason == RotationFillReason.CHECKIN_UNCONFIRMED),
        )
        .where(
            Rotation.status == RotationStatus.RUNNING,
            RotationShift.checkin_status == RotationCheckinStatus.SEEKING_FILL,
            RotationShift.start_utc <= noshow_start_cutoff,
            RotationShift.end_utc > normalized_now,
        )
        .order_by(RotationShift.start_utc.asc(), RotationShift.id.asc())
        .execution_options(populate_existing=True)
    )
    rows = (await session.execute(statement)).all()
    return [_build_due_shift_dto(row) for row in rows]


async def select_due_fill_escalation_requests(
    *,
    session: AsyncSession,
    curr_time: datetime,
) -> list[RotationSchedulerDueFillRequest]:
    """Selects active fill requests on running rotations due for their next escalation batch.

    Args:
        session: Active SQLAlchemy async session.
        curr_time: Current UTC timestamp.

    Returns:
        List of `RotationSchedulerDueFillRequest` entries ordered by `next_escalation_at`
        and `fill_request_id`.
    """
    normalized_now = ensure_utc_datetime(curr_time)
    statement = (
        select(
            RotationFillRequest,
            Rotation.server_id,
            Party.channel_id,
            Party.alias,
            RotationTeam.id.label("team_id"),
            RotationTeam.name.label("team_name"),
            RotationSlot.name.label("slot_name"),
        )
        .join(Rotation, Rotation.id == RotationFillRequest.rotation_id)
        .join(Party, Party.id == Rotation.id)
        .join(RotationSlot, RotationSlot.id == RotationFillRequest.slot_id)
        .join(RotationTeam, RotationTeam.id == RotationSlot.team_id)
        .where(
            Rotation.status == RotationStatus.RUNNING,
            RotationFillRequest.status == RotationFillStatus.ACTIVE,
            RotationFillRequest.next_escalation_at.is_not(None),
            RotationFillRequest.next_escalation_at <= normalized_now,
            RotationFillRequest.gap_end_utc > normalized_now,
        )
        .order_by(RotationFillRequest.next_escalation_at.asc(), RotationFillRequest.id.asc())
        .execution_options(populate_existing=True)
    )
    rows = (await session.execute(statement)).all()
    results: list[RotationSchedulerDueFillRequest] = []
    for row in rows:
        fill_req: RotationFillRequest = row.RotationFillRequest
        results.append(
            RotationSchedulerDueFillRequest(
                fill_request_id=fill_req.id,
                rotation_id=fill_req.rotation_id,
                server_id=int(row.server_id),
                channel_id=int(row.channel_id),
                alias=row.alias,
                team_id=row.team_id,
                team_name=row.team_name,
                slot_id=fill_req.slot_id,
                slot_name=row.slot_name,
                shift_id=fill_req.shift_id,
                requested_by_user_id=(
                    int(fill_req.requested_by_user_id) if fill_req.requested_by_user_id is not None else None
                ),
                reason=fill_req.reason,
                gap_start_utc=fill_req.gap_start_utc,
                gap_end_utc=fill_req.gap_end_utc,
                pinged_user_ids=tuple(int(uid) for uid in fill_req.pinged_user_ids),
                next_escalation_at=fill_req.next_escalation_at,
                prompt_message_id=(int(fill_req.prompt_message_id) if fill_req.prompt_message_id is not None else None),
            )
        )
    return results


async def select_running_rotations_needing_horizon_replenishment(
    *,
    session: AsyncSession,
    curr_time: datetime,
) -> list[RotationSchedulerHorizonCandidate]:
    """Selects running rotations whose schedule horizon has shrunk to 18 hours or less.

    Args:
        session: Active SQLAlchemy async session.
        curr_time: Current UTC timestamp.

    Returns:
        List of `RotationSchedulerHorizonCandidate` entries ordered by `horizon_end_utc`
        and `rotation_id`.
    """
    normalized_now = ensure_utc_datetime(curr_time)
    horizon_cutoff = normalized_now + _HORIZON_REPLENISH_THRESHOLD_DELTA
    statement = (
        _base_running_rotation_candidate_select()
        .where(Rotation.horizon_end_utc <= horizon_cutoff)
        .order_by(Rotation.horizon_end_utc.asc(), Rotation.id.asc())
    )
    rows = (await session.execute(statement)).all()
    return [_build_horizon_candidate_dto(row) for row in rows]


async def select_running_rotations_for_sticky_sync(
    *,
    session: AsyncSession,
) -> list[RotationSchedulerHorizonCandidate]:
    """Selects all running rotations for startup sticky cache warmup and boundary sync.

    Args:
        session: Active SQLAlchemy async session.

    Returns:
        List of `RotationSchedulerHorizonCandidate` entries ordered by `server_id` and `rotation_id`.
    """
    statement = _base_running_rotation_candidate_select().order_by(
        Rotation.server_id.asc(),
        Rotation.id.asc(),
    )
    rows = (await session.execute(statement)).all()
    return [_build_horizon_candidate_dto(row) for row in rows]


async def select_rotation_sticky_snapshot(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    server_id: int,
    curr_time: datetime,
) -> RotationStickySnapshot | None:
    """Loads teams, slots, active/future shifts, and active fill requests for sticky rendering.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Normalized rotation UUID primary key.
        server_id: Normalized Discord server snowflake ID.
        curr_time: Current UTC cutoff used to exclude ended shifts and expired fill requests.

    Returns:
        A `RotationStickySnapshot`, or `None` if the rotation does not exist in `server_id`.
    """
    normalized_now = ensure_utc_datetime(curr_time)

    # Step 1: Load the rotation with its party metadata, teams, and slots in one eager query.
    rotation_stmt = (
        select(Rotation)
        .options(
            selectinload(Rotation.party),
            selectinload(Rotation.teams).selectinload(RotationTeam.slots),
        )
        .where(Rotation.id == rotation_id, Rotation.server_id == server_id)
        .execution_options(populate_existing=True)
    )
    rotation = await session.scalar(rotation_stmt)
    if rotation is None:
        return None
    if rotation.party.channel_id is None:
        raise ValueError(f"Rotation {rotation_id} is missing a bound channel_id")

    # Step 2: Load all shifts ending after `curr_time` and active fill requests ending after `curr_time`.
    shifts_stmt = (
        select(RotationShift)
        .where(
            RotationShift.rotation_id == rotation_id,
            RotationShift.end_utc > normalized_now,
        )
        .order_by(RotationShift.start_utc.asc(), RotationShift.slot_id.asc(), RotationShift.id.asc())
        .execution_options(populate_existing=True)
    )
    shifts = tuple((await session.scalars(shifts_stmt)).all())

    fills_stmt = (
        select(RotationFillRequest)
        .where(
            RotationFillRequest.rotation_id == rotation_id,
            RotationFillRequest.status == RotationFillStatus.ACTIVE,
            RotationFillRequest.gap_end_utc > normalized_now,
        )
        .order_by(RotationFillRequest.gap_start_utc.asc(), RotationFillRequest.id.asc())
        .execution_options(populate_existing=True)
    )
    active_fills = tuple((await session.scalars(fills_stmt)).all())

    return RotationStickySnapshot(
        rotation_id=rotation.id,
        server_id=int(rotation.server_id),
        channel_id=int(rotation.party.channel_id),
        alias=rotation.party.alias,
        name=rotation.party.name,
        status=rotation.status,
        horizon_end_utc=rotation.horizon_end_utc,
        sticky_message_id=int(rotation.sticky_message_id) if rotation.sticky_message_id is not None else None,
        teams=tuple(rotation.teams),
        shifts=shifts,
        active_fill_requests=active_fills,
    )


async def select_active_rotation_roster_first_characters(
    *,
    session: AsyncSession,
) -> list[ActiveRosterCharacterRef]:
    """Selects the oldest registered character for each user on any running rotation roster.

    Args:
        session: Active SQLAlchemy async session.

    Returns:
        List of `ActiveRosterCharacterRef` entries ordered by `user_id` ascending.
    """
    running_roster_users = (
        select(PartyMember.user_id)
        .join(Rotation, Rotation.id == PartyMember.party_id)
        .where(
            Rotation.status == RotationStatus.RUNNING,
            PartyMember.membership_type == PartyMembershipType.PERMANENT,
        )
        .distinct()
        .subquery()
    )
    statement = (
        select(UserCharacter.user_id, UserCharacter.name)
        .distinct(UserCharacter.user_id)
        .where(UserCharacter.user_id.in_(select(running_roster_users.c.user_id)))
        .order_by(UserCharacter.user_id.asc(), UserCharacter.created_at.asc(), UserCharacter.id.asc())
    )
    rows = (await session.execute(statement)).all()
    return [ActiveRosterCharacterRef(user_id=int(row.user_id), character_name=row.name) for row in rows]


async def expire_past_active_fill_requests(
    *,
    session: AsyncSession,
    curr_time: datetime,
) -> list[ExpiredFillPromptRef]:
    """Marks active fill requests whose `gap_end_utc <= curr_time` as expired.

    Args:
        session: Active SQLAlchemy async session.
        curr_time: Current UTC cutoff timestamp.

    Returns:
        List of `ExpiredFillPromptRef` entries for each fill request transitioned to `expired`.
    """
    normalized_now = ensure_utc_datetime(curr_time)

    # Atomically transition expired active fill requests and return their channel metadata in one query.
    statement = (
        update(RotationFillRequest)
        .where(
            RotationFillRequest.status == RotationFillStatus.ACTIVE,
            RotationFillRequest.gap_end_utc <= normalized_now,
            Rotation.id == RotationFillRequest.rotation_id,
            Party.id == Rotation.id,
        )
        .values(
            status=RotationFillStatus.EXPIRED,
            next_escalation_at=None,
            updated_at=normalized_now,
        )
        .returning(
            RotationFillRequest.id,
            RotationFillRequest.rotation_id,
            Rotation.server_id,
            Party.channel_id,
            RotationFillRequest.prompt_message_id,
            RotationFillRequest.gap_end_utc,
        )
        .execution_options(synchronize_session=False)
    )
    rows = (await session.execute(statement)).all()
    if not rows:
        return []

    sorted_rows = sorted(rows, key=lambda row: (ensure_utc_datetime(row.gap_end_utc), row.id))
    return [
        ExpiredFillPromptRef(
            fill_request_id=row.id,
            rotation_id=row.rotation_id,
            server_id=int(row.server_id),
            channel_id=int(row.channel_id),
            prompt_message_id=int(row.prompt_message_id) if row.prompt_message_id is not None else None,
        )
        for row in sorted_rows
    ]


async def mark_missed_pending_checkins_not_required(
    *,
    session: AsyncSession,
    curr_time: datetime,
) -> int:
    """Flips `pending` shifts whose `start_utc <= curr_time` to `not_required`.

    Args:
        session: Active SQLAlchemy async session.
        curr_time: Current UTC cutoff timestamp.

    Returns:
        Number of shift rows updated to `not_required`.
    """
    normalized_now = ensure_utc_datetime(curr_time)
    statement = (
        update(RotationShift)
        .where(
            RotationShift.checkin_status == RotationCheckinStatus.PENDING,
            RotationShift.start_utc <= normalized_now,
        )
        .values(
            checkin_status=RotationCheckinStatus.NOT_REQUIRED,
            updated_at=normalized_now,
        )
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return int(result.rowcount or 0)


async def delete_expired_rotation_history(
    *,
    session: AsyncSession,
    curr_time: datetime,
) -> RotationHistoricalPruneResult:
    """Prunes shifts > 7 days old, terminal fill requests > 24 hours old, and expired opt-outs.

    Args:
        session: Active SQLAlchemy async session.
        curr_time: Current UTC maintenance timestamp.

    Returns:
        A `RotationHistoricalPruneResult` summarizing deleted row counts.
    """
    normalized_now = ensure_utc_datetime(curr_time)
    shift_cutoff = normalized_now - _SHIFT_PRUNE_RETENTION
    fill_cutoff = normalized_now - _FILL_PRUNE_RETENTION

    # Step 1: Delete shifts older than 7 days (`fk_rotation_fill_requests_shift` uses SET NULL on shift_id).
    shifts_result = await session.execute(
        delete(RotationShift).where(RotationShift.end_utc < shift_cutoff).execution_options(synchronize_session=False)
    )
    # Step 2: Delete terminal fill requests older than 24 hours while preserving active ones.
    fills_result = await session.execute(
        delete(RotationFillRequest)
        .where(
            RotationFillRequest.status != RotationFillStatus.ACTIVE,
            RotationFillRequest.gap_end_utc < fill_cutoff,
        )
        .execution_options(synchronize_session=False)
    )
    # Step 3: Delete opt-out windows that have already ended.
    opt_outs_result = await session.execute(
        delete(RotationOptOut)
        .where(RotationOptOut.end_utc <= normalized_now)
        .execution_options(synchronize_session=False)
    )

    return RotationHistoricalPruneResult(
        deleted_shifts_count=int(shifts_result.rowcount or 0),
        deleted_fill_requests_count=int(fills_result.rowcount or 0),
        deleted_opt_outs_count=int(opt_outs_result.rowcount or 0),
    )


async def update_rotation_sticky_message_id(
    *,
    session: AsyncSession,
    rotation_id: UUID,
    server_id: int,
    sticky_message_id: int | None,
    curr_time: datetime,
) -> bool:
    """Persists or clears `Rotation.sticky_message_id` for a server's rotation.

    Args:
        session: Active SQLAlchemy async session.
        rotation_id: Normalized rotation UUID primary key.
        server_id: Normalized Discord server snowflake ID.
        sticky_message_id: Discord message ID of the sticky claim board, or `None` to clear.
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        `True` if a matching rotation row was updated, otherwise `False`.
    """
    normalized_now = ensure_utc_datetime(curr_time)
    statement = (
        update(Rotation)
        .where(Rotation.id == rotation_id, Rotation.server_id == server_id)
        .values(sticky_message_id=sticky_message_id, updated_at=normalized_now)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return bool((result.rowcount or 0) > 0)
