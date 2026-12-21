"""SQLAlchemy implementation of `RotationFillRequestRepository`."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.errors import is_exclusion_violation, is_foreign_key_violation, is_unique_violation
from data.common.validators import ensure_utc_datetime
from data.rotation_v2.constants import RotationFillStatus, RotationStatus
from data.rotation_v2.errors import (
    RotationFillConflictKind,
    RotationFillRequestConflictError,
    RotationFillRequestNotFoundError,
    RotationSlotNotFoundError,
)
from data.rotation_v2.grid import floor_30m
from data.rotation_v2.models import Rotation, RotationFillRequest
from data.rotation_v2.repositories.common import require_rotation_exists, to_fill_request_record
from data.rotation_v2.types import RotationFillRequestRecord
from data.rotation_v2.validators import (
    CloseFillRequestInput,
    CreateFillRequestInput,
    UpdateFillRequestProgressInput,
)
from utils.types import UnsetType


class SqlAlchemyRotationFillRequestRepository:
    """Thin SQLAlchemy persistence repository for Needs Cover and OPEN gap fill searches."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, *, fill_request_id: UUID) -> RotationFillRequestRecord | None:
        """Loads one fill request by primary key, or `None` if absent."""
        statement = (
            select(RotationFillRequest)
            .where(RotationFillRequest.id == fill_request_id)
            .execution_options(populate_existing=True)
        )
        row = await self._session.scalar(statement)
        return to_fill_request_record(row) if row is not None else None

    async def list_active_for_rotation(self, *, rotation_id: UUID) -> tuple[RotationFillRequestRecord, ...]:
        """Lists active fill requests for `rotation_id` ordered by gap start."""
        statement = (
            select(RotationFillRequest)
            .where(
                RotationFillRequest.rotation_id == rotation_id,
                RotationFillRequest.status == RotationFillStatus.ACTIVE,
            )
            .order_by(RotationFillRequest.gap_start_utc.asc(), RotationFillRequest.id.asc())
            .execution_options(populate_existing=True)
        )
        rows = (await self._session.scalars(statement)).all()
        return tuple(to_fill_request_record(row) for row in rows)

    async def list_due_pings(self, *, as_of_utc: datetime) -> tuple[RotationFillRequestRecord, ...]:
        """Lists active fill requests on running rotations due for their next ping batch."""
        as_of = ensure_utc_datetime(as_of_utc)
        statement = (
            select(RotationFillRequest)
            .join(Rotation, Rotation.id == RotationFillRequest.rotation_id)
            .where(
                Rotation.status == RotationStatus.RUNNING,
                RotationFillRequest.status == RotationFillStatus.ACTIVE,
                RotationFillRequest.next_ping_at.is_not(None),
                RotationFillRequest.next_ping_at <= as_of,
                RotationFillRequest.gap_end_utc > as_of,
            )
            .order_by(RotationFillRequest.next_ping_at.asc(), RotationFillRequest.id.asc())
            .execution_options(populate_existing=True)
        )
        rows = (await self._session.scalars(statement)).all()
        return tuple(to_fill_request_record(row) for row in rows)

    async def list_due_rollovers(self, *, as_of_utc: datetime) -> tuple[RotationFillRequestRecord, ...]:
        """Lists active fill requests whose `current_target_block_utc` lags behind the current block."""
        as_of = ensure_utc_datetime(as_of_utc)
        current_block = floor_30m(ts=as_of)
        statement = (
            select(RotationFillRequest)
            .join(Rotation, Rotation.id == RotationFillRequest.rotation_id)
            .where(
                Rotation.status == RotationStatus.RUNNING,
                RotationFillRequest.status == RotationFillStatus.ACTIVE,
                RotationFillRequest.current_target_block_utc < current_block,
                RotationFillRequest.gap_end_utc > as_of,
            )
            .order_by(RotationFillRequest.current_target_block_utc.asc(), RotationFillRequest.id.asc())
            .execution_options(populate_existing=True)
        )
        rows = (await self._session.scalars(statement)).all()
        return tuple(to_fill_request_record(row) for row in rows)

    async def list_expired_active(self, *, as_of_utc: datetime) -> tuple[RotationFillRequestRecord, ...]:
        """Lists active fill requests on running rotations whose `gap_end_utc` has passed."""
        as_of = ensure_utc_datetime(as_of_utc)
        statement = (
            select(RotationFillRequest)
            .join(Rotation, Rotation.id == RotationFillRequest.rotation_id)
            .where(
                Rotation.status == RotationStatus.RUNNING,
                RotationFillRequest.status == RotationFillStatus.ACTIVE,
                RotationFillRequest.gap_end_utc <= as_of,
            )
            .order_by(RotationFillRequest.gap_end_utc.asc(), RotationFillRequest.id.asc())
            .execution_options(populate_existing=True)
        )
        rows = (await self._session.scalars(statement)).all()
        return tuple(to_fill_request_record(row) for row in rows)

    async def create(self, payload: CreateFillRequestInput) -> RotationFillRequestRecord:
        """Creates an active fill request inside a savepoint and translates overlap/holder conflicts."""
        fill_request = RotationFillRequest(
            id=uuid4(),
            rotation_id=payload.rotation_id,
            slot_id=payload.slot_id,
            holder_user_id=payload.holder_user_id,
            requested_by_user_id=payload.requested_by_user_id,
            reason=payload.reason,
            gap_start_utc=payload.gap_start_utc,
            gap_end_utc=payload.gap_end_utc,
            current_target_block_utc=payload.current_target_block_utc,
            status=RotationFillStatus.ACTIVE,
            pinged_user_ids=[],
            next_ping_at=payload.next_ping_at,
            prompt_message_id=payload.prompt_message_id,
            created_at=payload.curr_time,
            updated_at=payload.curr_time,
        )
        try:
            async with self._session.begin_nested():
                self._session.add(fill_request)
                await self._session.flush()
        except IntegrityError as err:
            if is_exclusion_violation(exc=err, constraint_name="excl_rotation_fill_requests_active_slot_gap"):
                raise RotationFillRequestConflictError(
                    slot_id=payload.slot_id,
                    gap_start_utc=payload.gap_start_utc,
                    conflict_kind=RotationFillConflictKind.SLOT_GAP,
                ) from err
            if is_unique_violation(exc=err, constraint_name="uq_rotation_fill_requests_active_slot_holder"):
                raise RotationFillRequestConflictError(
                    slot_id=payload.slot_id,
                    gap_start_utc=payload.gap_start_utc,
                    conflict_kind=RotationFillConflictKind.ACTIVE_HOLDER,
                ) from err
            if is_foreign_key_violation(exc=err, constraint_name="fk_rotation_fill_requests_rotation_slot"):
                # Verify rotation existence first so a deleted rotation reports RotationNotFoundError.
                await require_rotation_exists(
                    session=self._session,
                    rotation_id=payload.rotation_id,
                )
                raise RotationSlotNotFoundError(
                    slot_id=payload.slot_id,
                    rotation_id=payload.rotation_id,
                ) from err
            raise
        return to_fill_request_record(fill_request)

    async def update_progress(self, payload: UpdateFillRequestProgressInput) -> RotationFillRequestRecord:
        """Applies partial progress updates (pinged users, rollover target, next ping, or prompt ID)."""
        if not payload.has_changes:
            existing = await self.get(fill_request_id=payload.fill_request_id)
            if existing is None:
                raise RotationFillRequestNotFoundError(fill_request_id=payload.fill_request_id)
            return existing

        values: dict[str, object] = {"updated_at": payload.curr_time}
        if not isinstance(payload.pinged_user_ids, UnsetType):
            values["pinged_user_ids"] = list(payload.pinged_user_ids)
        if not isinstance(payload.current_target_block_utc, UnsetType):
            values["current_target_block_utc"] = payload.current_target_block_utc
        if not isinstance(payload.next_ping_at, UnsetType):
            values["next_ping_at"] = payload.next_ping_at
        if not isinstance(payload.prompt_message_id, UnsetType):
            values["prompt_message_id"] = payload.prompt_message_id

        statement = (
            update(RotationFillRequest)
            .where(
                RotationFillRequest.id == payload.fill_request_id,
                RotationFillRequest.status == RotationFillStatus.ACTIVE,
            )
            .values(**values)
            .returning(RotationFillRequest)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        updated = await self._session.scalar(statement)
        if updated is not None:
            return to_fill_request_record(updated)

        # If no active row updated, distinguish a missing record from an already-closed request
        # so concurrent close races do not mutate terminal rows or trip closed_no_next_ping.
        existing = await self.get(fill_request_id=payload.fill_request_id)
        if existing is None:
            raise RotationFillRequestNotFoundError(fill_request_id=payload.fill_request_id)
        return existing

    async def close(self, payload: CloseFillRequestInput) -> RotationFillRequestRecord:
        """Atomically closes an active fill request without overwriting already-terminal rows."""
        statement = (
            update(RotationFillRequest)
            .where(
                RotationFillRequest.id == payload.fill_request_id,
                RotationFillRequest.status == RotationFillStatus.ACTIVE,
            )
            .values(
                status=payload.status,
                next_ping_at=None,
                updated_at=payload.curr_time,
            )
            .returning(RotationFillRequest)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        updated = await self._session.scalar(statement)
        if updated is not None:
            return to_fill_request_record(updated)

        existing = await self.get(fill_request_id=payload.fill_request_id)
        if existing is None:
            raise RotationFillRequestNotFoundError(fill_request_id=payload.fill_request_id)
        return existing

    async def cancel_all_for_rotation(
        self,
        *,
        rotation_id: UUID,
        curr_time: datetime,
    ) -> tuple[UUID, ...]:
        """Cancels all active fill requests in `rotation_id` and returns their IDs."""
        normalized_now = ensure_utc_datetime(curr_time)
        statement = (
            update(RotationFillRequest)
            .where(
                RotationFillRequest.rotation_id == rotation_id,
                RotationFillRequest.status == RotationFillStatus.ACTIVE,
            )
            .values(
                status=RotationFillStatus.CANCELLED,
                next_ping_at=None,
                updated_at=normalized_now,
            )
            .returning(RotationFillRequest.id)
            .execution_options(synchronize_session=False)
        )
        cancelled_ids = (await self._session.scalars(statement)).all()
        return tuple(sorted(cancelled_ids))
