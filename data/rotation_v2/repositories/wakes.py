"""SQLAlchemy implementation of `RotationSchedulerWakeRepository`."""

from datetime import datetime, timedelta
from typing import Any, Final
from uuid import UUID

from sqlalchemy import Select, String, cast, delete, exists, literal, or_, select, union_all
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from data.common.models import UTCDateTime
from data.common.validators import ensure_utc_datetime
from data.rotation_v2.constants import (
    WAKE_KIND_PRIORITY,
    RotationBlockState,
    RotationCheckinStatus,
    RotationFillStatus,
    RotationStatus,
    RotationWakeKind,
)
from data.rotation_v2.grid import BLOCK_STEP, floor_30m
from data.rotation_v2.models import (
    Rotation,
    RotationBlock,
    RotationCheckin,
    RotationFillRequest,
    RotationOptOut,
    RotationPlaytimeSession,
)
from data.rotation_v2.types import NextWakeDescriptor, RotationPruneResult
from data.rotation_v2.validators import PruneHistoryInput

DEFAULT_CHECKIN_LEAD: Final[timedelta] = timedelta(minutes=15)
DEFAULT_HORIZON_REPLENISH_THRESHOLD: Final[timedelta] = timedelta(hours=18)


class SqlAlchemyRotationSchedulerWakeRepository:
    """Computes the earliest pending scheduler wake and prunes expired rotation history."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        checkin_lead: timedelta = DEFAULT_CHECKIN_LEAD,
        horizon_replenish_threshold: timedelta = DEFAULT_HORIZON_REPLENISH_THRESHOLD,
    ) -> None:
        if checkin_lead <= timedelta(0):
            raise ValueError("checkin_lead must be positive")
        if horizon_replenish_threshold <= timedelta(0):
            raise ValueError("horizon_replenish_threshold must be positive")
        self._session = session
        self._checkin_lead = checkin_lead
        self._horizon_replenish_threshold = horizon_replenish_threshold

    def _wake_offset(self, wake_kind: RotationWakeKind) -> timedelta:
        if wake_kind is RotationWakeKind.CHECKIN_DUE:
            return -self._checkin_lead
        if wake_kind is RotationWakeKind.FILL_BLOCK_ROLLOVER:
            return BLOCK_STEP
        if wake_kind is RotationWakeKind.HORIZON_REPLENISH:
            return -self._horizon_replenish_threshold
        return timedelta(0)

    def _build_checkin_branches(
        self,
        *,
        current_block: datetime,
        block_interval: Any,
    ) -> tuple[Select[str, datetime, UUID, UUID], Select[str, datetime, UUID, UUID]]:
        """Builds wake branches for missing check-in prompts and active check-in deadlines."""
        prev_block = aliased(RotationBlock)
        # Ignore any past block (< current_block), even if confirmed, so an outage across a
        # confirmed -> unconfirmed boundary cannot orphan the remaining unconfirmed shift.
        has_previous_continuous_block = exists(
            select(1).where(
                prev_block.slot_id == RotationBlock.slot_id,
                prev_block.user_id == RotationBlock.user_id,
                prev_block.block_start_utc == RotationBlock.block_start_utc - block_interval,
                prev_block.block_start_utc >= current_block,
            )
        )
        has_active_checkin = exists(
            select(1).where(
                RotationCheckin.slot_id == RotationBlock.slot_id,
                RotationCheckin.user_id == RotationBlock.user_id,
                RotationCheckin.shift_start_utc == RotationBlock.block_start_utc,
                RotationCheckin.status == RotationCheckinStatus.PINGED,
            )
        )
        checkin_due_branch = (
            select(
                literal(RotationWakeKind.CHECKIN_DUE.value, String).label("wake_kind"),
                RotationBlock.block_start_utc.label("raw_ts"),
                RotationBlock.rotation_id.label("rotation_id"),
                RotationBlock.slot_id.label("target_id"),
            )
            .join(Rotation, Rotation.id == RotationBlock.rotation_id)
            .where(
                Rotation.status == RotationStatus.RUNNING,
                RotationBlock.state == RotationBlockState.UNCONFIRMED,
                RotationBlock.block_start_utc >= current_block,
                or_(RotationBlock.starts_new_stint.is_(True), ~has_previous_continuous_block),
                ~has_active_checkin,
            )
            .order_by(
                RotationBlock.block_start_utc.asc(),
                RotationBlock.rotation_id.asc(),
                RotationBlock.slot_id.asc(),
            )
            .limit(1)
        )

        checkin_deadline_branch = (
            select(
                literal(RotationWakeKind.CHECKIN_DEADLINE.value, String).label("wake_kind"),
                RotationCheckin.deadline_at.label("raw_ts"),
                RotationCheckin.rotation_id.label("rotation_id"),
                RotationCheckin.id.label("target_id"),
            )
            .join(Rotation, Rotation.id == RotationCheckin.rotation_id)
            .where(
                Rotation.status == RotationStatus.RUNNING,
                RotationCheckin.status == RotationCheckinStatus.PINGED,
            )
            .order_by(
                RotationCheckin.deadline_at.asc(),
                RotationCheckin.rotation_id.asc(),
                RotationCheckin.id.asc(),
            )
            .limit(1)
        )
        return checkin_due_branch, checkin_deadline_branch

    def _build_fill_branches(
        self,
        *,
        now: datetime,
        block_interval: Any,
    ) -> tuple[
        Select[str, datetime | None, UUID, UUID],
        Select[str, datetime, UUID, UUID],
        Select[str, datetime, UUID, UUID],
    ]:
        """Builds wake branches for fill ping batches, 30-minute rollovers, and expirations."""
        fill_ping_branch = (
            select(
                literal(RotationWakeKind.FILL_PING_DUE.value, String).label("wake_kind"),
                RotationFillRequest.next_ping_at.label("raw_ts"),
                RotationFillRequest.rotation_id.label("rotation_id"),
                RotationFillRequest.id.label("target_id"),
            )
            .join(Rotation, Rotation.id == RotationFillRequest.rotation_id)
            .where(
                Rotation.status == RotationStatus.RUNNING,
                RotationFillRequest.status == RotationFillStatus.ACTIVE,
                RotationFillRequest.next_ping_at.is_not(None),
                RotationFillRequest.gap_end_utc > now,
            )
            .order_by(
                RotationFillRequest.next_ping_at.asc(),
                RotationFillRequest.rotation_id.asc(),
                RotationFillRequest.id.asc(),
            )
            .limit(1)
        )

        fill_rollover_branch = (
            select(
                literal(RotationWakeKind.FILL_BLOCK_ROLLOVER.value, String).label("wake_kind"),
                RotationFillRequest.current_target_block_utc.label("raw_ts"),
                RotationFillRequest.rotation_id.label("rotation_id"),
                RotationFillRequest.id.label("target_id"),
            )
            .join(Rotation, Rotation.id == RotationFillRequest.rotation_id)
            .where(
                Rotation.status == RotationStatus.RUNNING,
                RotationFillRequest.status == RotationFillStatus.ACTIVE,
                RotationFillRequest.gap_end_utc > now,
                RotationFillRequest.current_target_block_utc + block_interval < RotationFillRequest.gap_end_utc,
            )
            .order_by(
                RotationFillRequest.current_target_block_utc.asc(),
                RotationFillRequest.rotation_id.asc(),
                RotationFillRequest.id.asc(),
            )
            .limit(1)
        )

        fill_expire_branch = (
            select(
                literal(RotationWakeKind.FILL_EXPIRE.value, String).label("wake_kind"),
                RotationFillRequest.gap_end_utc.label("raw_ts"),
                RotationFillRequest.rotation_id.label("rotation_id"),
                RotationFillRequest.id.label("target_id"),
            )
            .join(Rotation, Rotation.id == RotationFillRequest.rotation_id)
            .where(
                Rotation.status == RotationStatus.RUNNING,
                RotationFillRequest.status == RotationFillStatus.ACTIVE,
            )
            .order_by(
                RotationFillRequest.gap_end_utc.asc(),
                RotationFillRequest.rotation_id.asc(),
                RotationFillRequest.id.asc(),
            )
            .limit(1)
        )
        return fill_ping_branch, fill_rollover_branch, fill_expire_branch

    def _build_horizon_branch(self) -> Select[str, datetime | None, UUID, UUID]:
        """Builds the wake branch for running rotations needing horizon replenishment."""
        return (
            select(
                literal(RotationWakeKind.HORIZON_REPLENISH.value, String).label("wake_kind"),
                Rotation.horizon_end_utc.label("raw_ts"),
                Rotation.id.label("rotation_id"),
                cast(literal(None), PG_UUID(as_uuid=True)).label("target_id"),
            )
            .where(
                Rotation.status == RotationStatus.RUNNING,
                Rotation.horizon_end_utc.is_not(None),
            )
            .order_by(Rotation.horizon_end_utc.asc(), Rotation.id.asc())
            .limit(1)
        )

    def _build_playtime_branches(
        self,
        *,
        current_block: datetime,
        block_interval: Any,
    ) -> tuple[
        Select[str, datetime, UUID, UUID],
        Select[str, datetime, UUID, UUID | None],
        Select[str, datetime, UUID, UUID | None],
        Select[str, datetime, UUID, UUID],
    ]:
        """Builds wake branches covering missed, active, and upcoming playtime boundaries."""
        has_matching_open_session = exists(
            select(1).where(
                RotationPlaytimeSession.slot_id.is_not(None),
                RotationPlaytimeSession.slot_id == RotationBlock.slot_id,
                RotationPlaytimeSession.user_id == RotationBlock.user_id,
                RotationPlaytimeSession.ended_at.is_(None),
            )
        )
        playtime_missed_start_branch = (
            select(
                literal(RotationWakeKind.PLAYTIME_BOUNDARY.value, String).label("wake_kind"),
                RotationBlock.block_start_utc.label("raw_ts"),
                RotationBlock.rotation_id.label("rotation_id"),
                RotationBlock.slot_id.label("target_id"),
            )
            .join(Rotation, Rotation.id == RotationBlock.rotation_id)
            .where(
                Rotation.status == RotationStatus.RUNNING,
                RotationBlock.state != RotationBlockState.UNCONFIRMED,
                RotationBlock.block_start_utc == current_block,
                ~has_matching_open_session,
            )
            .order_by(
                RotationBlock.block_start_utc.asc(),
                RotationBlock.rotation_id.asc(),
                RotationBlock.slot_id.asc(),
            )
            .limit(1)
        )

        has_covering_active_block = exists(
            select(1).where(
                RotationBlock.slot_id == RotationPlaytimeSession.slot_id,
                RotationBlock.user_id == RotationPlaytimeSession.user_id,
                RotationBlock.block_start_utc == current_block,
                RotationBlock.state != RotationBlockState.UNCONFIRMED,
            )
        )
        playtime_missed_end_branch = (
            select(
                literal(RotationWakeKind.PLAYTIME_BOUNDARY.value, String).label("wake_kind"),
                literal(current_block, UTCDateTime()).label("raw_ts"),
                RotationPlaytimeSession.rotation_id.label("rotation_id"),
                RotationPlaytimeSession.slot_id.label("target_id"),
            )
            .join(Rotation, Rotation.id == RotationPlaytimeSession.rotation_id)
            .where(
                Rotation.status == RotationStatus.RUNNING,
                RotationPlaytimeSession.ended_at.is_(None),
                ~has_covering_active_block,
            )
            .order_by(RotationPlaytimeSession.rotation_id.asc(), RotationPlaytimeSession.slot_id.asc())
            .limit(1)
        )

        # Wake only at the true end of an active session's contiguous confirmed/needs_cover run
        # (including before an explicit new stint) so unbroken shifts do not wake Neon every 30 minutes.
        next_block_alias = aliased(RotationBlock)
        has_next_continuous_block = exists(
            select(1).where(
                next_block_alias.slot_id == RotationBlock.slot_id,
                next_block_alias.user_id == RotationBlock.user_id,
                next_block_alias.block_start_utc == RotationBlock.block_start_utc + block_interval,
                next_block_alias.state != RotationBlockState.UNCONFIRMED,
                next_block_alias.starts_new_stint.is_(False),
            )
        )
        playtime_current_end_branch = (
            select(
                literal(RotationWakeKind.PLAYTIME_BOUNDARY.value, String).label("wake_kind"),
                (RotationBlock.block_start_utc + block_interval).label("raw_ts"),
                RotationPlaytimeSession.rotation_id.label("rotation_id"),
                RotationPlaytimeSession.slot_id.label("target_id"),
            )
            .join(Rotation, Rotation.id == RotationPlaytimeSession.rotation_id)
            .join(
                RotationBlock,
                (RotationBlock.slot_id == RotationPlaytimeSession.slot_id)
                & (RotationBlock.user_id == RotationPlaytimeSession.user_id)
                & (RotationBlock.block_start_utc >= current_block)
                & (RotationBlock.state != RotationBlockState.UNCONFIRMED),
            )
            .where(
                Rotation.status == RotationStatus.RUNNING,
                RotationPlaytimeSession.ended_at.is_(None),
                ~has_next_continuous_block,
            )
            .order_by(
                RotationBlock.block_start_utc.asc(),
                RotationPlaytimeSession.rotation_id.asc(),
                RotationPlaytimeSession.slot_id.asc(),
            )
            .limit(1)
        )

        # Skip continuation blocks that extend an already-confirmed/needs_cover run unless
        # explicitly marked as a new stint, so we only wake on shift starts, handoffs, or resets.
        prev_active_block = aliased(RotationBlock)
        has_prev_active_block = exists(
            select(1).where(
                prev_active_block.slot_id == RotationBlock.slot_id,
                prev_active_block.user_id == RotationBlock.user_id,
                prev_active_block.block_start_utc == RotationBlock.block_start_utc - block_interval,
                prev_active_block.state != RotationBlockState.UNCONFIRMED,
            )
        )
        playtime_next_start_branch = (
            select(
                literal(RotationWakeKind.PLAYTIME_BOUNDARY.value, String).label("wake_kind"),
                RotationBlock.block_start_utc.label("raw_ts"),
                RotationBlock.rotation_id.label("rotation_id"),
                RotationBlock.slot_id.label("target_id"),
            )
            .join(Rotation, Rotation.id == RotationBlock.rotation_id)
            .where(
                Rotation.status == RotationStatus.RUNNING,
                RotationBlock.state != RotationBlockState.UNCONFIRMED,
                RotationBlock.block_start_utc > current_block,
                or_(RotationBlock.starts_new_stint.is_(True), ~has_prev_active_block),
            )
            .order_by(
                RotationBlock.block_start_utc.asc(),
                RotationBlock.rotation_id.asc(),
                RotationBlock.slot_id.asc(),
            )
            .limit(1)
        )
        return (
            playtime_missed_start_branch,
            playtime_missed_end_branch,
            playtime_current_end_branch,
            playtime_next_start_branch,
        )

    async def get_next_wake(self, *, as_of_utc: datetime) -> NextWakeDescriptor | None:
        """Returns the earliest pending wake across all 7 scheduler wake kinds in one query."""
        now = ensure_utc_datetime(as_of_utc)
        current_block = floor_30m(ts=now)
        block_interval = literal(BLOCK_STEP, postgresql.INTERVAL())

        checkin_due_branch, checkin_deadline_branch = self._build_checkin_branches(
            current_block=current_block,
            block_interval=block_interval,
        )
        fill_ping_branch, fill_rollover_branch, fill_expire_branch = self._build_fill_branches(
            now=now,
            block_interval=block_interval,
        )
        horizon_branch = self._build_horizon_branch()
        (
            playtime_missed_start_branch,
            playtime_missed_end_branch,
            playtime_current_end_branch,
            playtime_next_start_branch,
        ) = self._build_playtime_branches(
            current_block=current_block,
            block_interval=block_interval,
        )

        statement = union_all(
            checkin_due_branch,
            checkin_deadline_branch,
            fill_ping_branch,
            fill_rollover_branch,
            fill_expire_branch,
            horizon_branch,
            playtime_missed_start_branch,
            playtime_missed_end_branch,
            playtime_current_end_branch,
            playtime_next_start_branch,
        )
        rows = (await self._session.execute(statement)).all()

        candidates: list[NextWakeDescriptor] = []
        for row in rows:
            if row.raw_ts is None:
                continue
            wake_kind = RotationWakeKind(row.wake_kind)
            wake_at_utc = ensure_utc_datetime(row.raw_ts) + self._wake_offset(wake_kind)
            rotation_id: UUID | None = row.rotation_id
            target_id: UUID | None = row.target_id
            candidates.append(
                NextWakeDescriptor(
                    wake_kind=wake_kind,
                    wake_at_utc=wake_at_utc,
                    rotation_id=rotation_id,
                    target_id=target_id,
                )
            )
        if not candidates:
            return None

        return min(
            candidates,
            key=lambda item: (
                item.wake_at_utc,
                WAKE_KIND_PRIORITY[item.wake_kind],
                str(item.rotation_id or ""),
                str(item.target_id or ""),
            ),
        )

    async def prune_history(self, payload: PruneHistoryInput) -> RotationPruneResult:
        """Deletes expired historical rows across blocks, check-ins, fills, opt-outs, and sessions."""
        block_interval = literal(BLOCK_STEP, postgresql.INTERVAL())
        # Keep blocks at or after an open playtime session's floored start so outages longer than
        # the retention window do not erase blocks needed by startup continuity reconciliation.
        needed_for_active_session = exists(
            select(literal(1))
            .select_from(RotationPlaytimeSession)
            .where(
                RotationPlaytimeSession.ended_at.is_(None),
                RotationPlaytimeSession.slot_id.is_not(None),
                RotationPlaytimeSession.slot_id == RotationBlock.slot_id,
                RotationPlaytimeSession.user_id == RotationBlock.user_id,
                RotationBlock.block_start_utc + block_interval > RotationPlaytimeSession.started_at,
            )
        )
        blocks_result = await self._session.execute(
            delete(RotationBlock)
            .where(
                RotationBlock.block_start_utc < payload.blocks_before_utc,
                ~needed_for_active_session,
            )
            .execution_options(synchronize_session=False)
        )
        checkins_result = await self._session.execute(
            delete(RotationCheckin)
            .where(
                RotationCheckin.status != RotationCheckinStatus.PINGED,
                RotationCheckin.shift_end_utc < payload.checkins_before_utc,
            )
            .execution_options(synchronize_session=False)
        )
        fills_result = await self._session.execute(
            delete(RotationFillRequest)
            .where(
                RotationFillRequest.status != RotationFillStatus.ACTIVE,
                RotationFillRequest.gap_end_utc < payload.fills_before_utc,
            )
            .execution_options(synchronize_session=False)
        )
        opt_outs_result = await self._session.execute(
            delete(RotationOptOut)
            .where(RotationOptOut.block_start_utc < payload.opt_outs_before_utc)
            .execution_options(synchronize_session=False)
        )
        sessions_result = await self._session.execute(
            delete(RotationPlaytimeSession)
            .where(
                RotationPlaytimeSession.ended_at.is_not(None),
                RotationPlaytimeSession.ended_at < payload.playtime_sessions_before_utc,
            )
            .execution_options(synchronize_session=False)
        )
        return RotationPruneResult(
            deleted_blocks_count=int(getattr(blocks_result, "rowcount", 0) or 0),
            deleted_checkins_count=int(getattr(checkins_result, "rowcount", 0) or 0),
            deleted_fill_requests_count=int(getattr(fills_result, "rowcount", 0) or 0),
            deleted_opt_outs_count=int(getattr(opt_outs_result, "rowcount", 0) or 0),
            deleted_playtime_sessions_count=int(getattr(sessions_result, "rowcount", 0) or 0),
        )
