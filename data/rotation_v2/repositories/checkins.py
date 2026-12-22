"""SQLAlchemy implementation of `RotationCheckinRepository`."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.errors import is_foreign_key_violation, is_unique_violation
from data.common.validators import ensure_utc_datetime, validate_positive_snowflake
from data.rotation_v2.constants import RotationCheckinStatus, RotationStatus
from data.rotation_v2.errors import (
    RotationCheckinConflictError,
    RotationCheckinNotFoundError,
    RotationSlotNotFoundError,
)
from data.rotation_v2.models import Rotation, RotationCheckin
from data.rotation_v2.repositories.common import require_rotation_exists, to_checkin_record
from data.rotation_v2.types import RotationCheckinRecord
from data.rotation_v2.validators import CreateCheckinInput, ResolveCheckinInput


class SqlAlchemyRotationCheckinRepository:
    """Thin SQLAlchemy persistence repository for 2-stage shift check-in records."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, *, checkin_id: UUID) -> RotationCheckinRecord | None:
        """Loads one check-in record by primary key, or `None` if absent."""
        statement = (
            select(RotationCheckin).where(RotationCheckin.id == checkin_id).execution_options(populate_existing=True)
        )
        row = await self._session.scalar(statement)
        return to_checkin_record(row) if row is not None else None

    async def list_due_deadlines(self, *, as_of_utc: datetime) -> tuple[RotationCheckinRecord, ...]:
        """Lists active check-ins on running rotations whose confirmation deadline has arrived."""
        as_of = ensure_utc_datetime(as_of_utc)
        statement = (
            select(RotationCheckin)
            .join(Rotation, Rotation.id == RotationCheckin.rotation_id)
            .where(
                Rotation.status == RotationStatus.RUNNING,
                RotationCheckin.status == RotationCheckinStatus.PINGED,
                RotationCheckin.deadline_at <= as_of,
            )
            .order_by(RotationCheckin.deadline_at.asc(), RotationCheckin.id.asc())
            .execution_options(populate_existing=True)
        )
        rows = (await self._session.scalars(statement)).all()
        return tuple(to_checkin_record(row) for row in rows)

    async def list_active_for_rotation(self, *, rotation_id: UUID) -> tuple[RotationCheckinRecord, ...]:
        """Lists active `pinged` check-ins for `rotation_id` ordered by shift start."""
        statement = (
            select(RotationCheckin)
            .where(
                RotationCheckin.rotation_id == rotation_id,
                RotationCheckin.status == RotationCheckinStatus.PINGED,
            )
            .order_by(RotationCheckin.shift_start_utc.asc(), RotationCheckin.id.asc())
            .execution_options(populate_existing=True)
        )
        rows = (await self._session.scalars(statement)).all()
        return tuple(to_checkin_record(row) for row in rows)

    async def create(self, payload: CreateCheckinInput) -> RotationCheckinRecord:
        """Inserts a new `pinged` check-in inside a savepoint and translates conflicts."""
        checkin = RotationCheckin(
            id=uuid4(),
            rotation_id=payload.rotation_id,
            slot_id=payload.slot_id,
            user_id=payload.user_id,
            shift_start_utc=payload.shift_start_utc,
            shift_end_utc=payload.shift_end_utc,
            status=RotationCheckinStatus.PINGED,
            message_id=payload.message_id,
            pinged_at=payload.pinged_at,
            deadline_at=payload.deadline_at,
            resolved_at=None,
            created_at=payload.pinged_at,
            updated_at=payload.pinged_at,
        )
        try:
            async with self._session.begin_nested():
                self._session.add(checkin)
                await self._session.flush()
        except IntegrityError as err:
            if is_unique_violation(exc=err, constraint_name="uq_rotation_checkins_active_slot_start"):
                raise RotationCheckinConflictError(
                    slot_id=payload.slot_id,
                    shift_start_utc=payload.shift_start_utc,
                ) from err
            if is_foreign_key_violation(exc=err, constraint_name="fk_rotation_checkins_rotation_slot"):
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
        return to_checkin_record(checkin)

    async def set_message_id(
        self,
        *,
        checkin_id: UUID,
        message_id: int | None,
        curr_time: datetime,
    ) -> RotationCheckinRecord:
        """Records or clears the Discord message ID on an active `pinged` check-in.

        Already-terminal rows are returned unchanged so concurrent resolution races
        cannot overwrite terminal metadata.
        """
        if message_id is not None:
            validate_positive_snowflake(value=message_id, field_name="message_id")
        normalized_now = ensure_utc_datetime(curr_time)
        statement = (
            update(RotationCheckin)
            .where(
                RotationCheckin.id == checkin_id,
                RotationCheckin.status == RotationCheckinStatus.PINGED,
            )
            .values(message_id=message_id, updated_at=normalized_now)
            .returning(RotationCheckin)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        updated = await self._session.scalar(statement)
        if updated is not None:
            return to_checkin_record(updated)

        # If no row updated from 'pinged', distinguish missing from already-terminal.
        existing = await self.get(checkin_id=checkin_id)
        if existing is None:
            raise RotationCheckinNotFoundError(checkin_id=checkin_id)
        return existing

    async def resolve(self, payload: ResolveCheckinInput) -> RotationCheckinRecord:
        """Atomically resolves a `pinged` check-in to a terminal status without overwriting closed rows."""
        statement = (
            update(RotationCheckin)
            .where(
                RotationCheckin.id == payload.checkin_id,
                RotationCheckin.status == RotationCheckinStatus.PINGED,
            )
            .values(
                status=payload.status,
                resolved_at=payload.resolved_at,
                updated_at=payload.resolved_at,
            )
            .returning(RotationCheckin)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        updated = await self._session.scalar(statement)
        if updated is not None:
            return to_checkin_record(updated)

        # If no row transitioned from 'pinged', distinguish missing from already-terminal.
        existing = await self.get(checkin_id=payload.checkin_id)
        if existing is None:
            raise RotationCheckinNotFoundError(checkin_id=payload.checkin_id)
        return existing

    async def cancel_all_for_rotation(
        self,
        *,
        rotation_id: UUID,
        resolved_at: datetime,
    ) -> tuple[UUID, ...]:
        """Cancels all active `pinged` check-ins in `rotation_id` and returns their IDs."""
        normalized_resolved_at = ensure_utc_datetime(resolved_at)
        statement = (
            update(RotationCheckin)
            .where(
                RotationCheckin.rotation_id == rotation_id,
                RotationCheckin.status == RotationCheckinStatus.PINGED,
            )
            .values(
                status=RotationCheckinStatus.CANCELLED,
                resolved_at=normalized_resolved_at,
                updated_at=normalized_resolved_at,
            )
            .returning(RotationCheckin.id)
            .execution_options(synchronize_session=False)
        )
        cancelled_ids = (await self._session.scalars(statement)).all()
        return tuple(sorted(cancelled_ids))
