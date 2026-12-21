"""SQLAlchemy implementation of `RotationPlaytimeRepository`."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, func, literal, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.errors import is_foreign_key_violation, is_unique_violation
from data.common.models import UTCDateTime
from data.common.validators import ensure_utc_datetime
from data.rotation_v2.constants import RotationPlaytimeEndReason
from data.rotation_v2.errors import (
    RotationExclusivityConflictKind,
    RotationNotFoundError,
    RotationPlaytimeSessionConflictError,
    RotationPlaytimeSessionNotFoundError,
    RotationSlotNotFoundError,
)
from data.rotation_v2.models import RotationPlaytimeSession, RotationPlaytimeTotal
from data.rotation_v2.repositories.common import (
    require_rotation_in_server,
    select_rolling_playtime_seconds,
    to_playtime_session_record,
    to_playtime_total_record,
)
from data.rotation_v2.types import RotationPlaytimeSessionRecord, RotationPlaytimeTotalRecord
from data.rotation_v2.validators import (
    ClosePlaytimeSessionInput,
    GetRollingPlaytimeInput,
    StartPlaytimeSessionInput,
)


class SqlAlchemyRotationPlaytimeRepository:
    """Thin SQLAlchemy persistence repository for active playtime sessions and permanent totals."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _increment_totals(
        self,
        *,
        rotation_id: UUID,
        seconds_by_user: dict[int, int],
        updated_at: datetime,
    ) -> None:
        """Atomically adds elapsed seconds into `rotation_playtime_totals` in one bulk upsert."""
        rows = [
            {
                "rotation_id": rotation_id,
                "user_id": user_id,
                "total_seconds": seconds,
                "updated_at": updated_at,
            }
            for user_id, seconds in sorted(seconds_by_user.items())
            if seconds > 0
        ]
        if not rows:
            return
        insert_stmt = pg_insert(RotationPlaytimeTotal).values(rows)
        upsert_stmt = insert_stmt.on_conflict_do_update(
            index_elements=[RotationPlaytimeTotal.rotation_id, RotationPlaytimeTotal.user_id],
            set_={
                "total_seconds": RotationPlaytimeTotal.total_seconds + insert_stmt.excluded.total_seconds,
                "updated_at": insert_stmt.excluded.updated_at,
            },
        )
        await self._session.execute(upsert_stmt)

    async def get_active_for_slot(self, *, slot_id: UUID) -> RotationPlaytimeSessionRecord | None:
        """Returns the open playtime session currently running on `slot_id`, or `None`."""
        statement = (
            select(RotationPlaytimeSession)
            .where(
                RotationPlaytimeSession.slot_id == slot_id,
                RotationPlaytimeSession.slot_id.is_not(None),
                RotationPlaytimeSession.ended_at.is_(None),
            )
            .execution_options(populate_existing=True)
        )
        row = await self._session.scalar(statement)
        return to_playtime_session_record(row) if row is not None else None

    async def get_active_for_user(
        self,
        *,
        server_id: int,
        user_id: int,
    ) -> RotationPlaytimeSessionRecord | None:
        """Returns the open playtime session currently running for `(server_id, user_id)`, or `None`."""
        statement = (
            select(RotationPlaytimeSession)
            .where(
                RotationPlaytimeSession.server_id == server_id,
                RotationPlaytimeSession.user_id == user_id,
                RotationPlaytimeSession.ended_at.is_(None),
            )
            .execution_options(populate_existing=True)
        )
        row = await self._session.scalar(statement)
        return to_playtime_session_record(row) if row is not None else None

    async def list_active_for_rotation(self, *, rotation_id: UUID) -> tuple[RotationPlaytimeSessionRecord, ...]:
        """Lists all open playtime sessions in `rotation_id` ordered by start time."""
        statement = (
            select(RotationPlaytimeSession)
            .where(
                RotationPlaytimeSession.rotation_id == rotation_id,
                RotationPlaytimeSession.ended_at.is_(None),
            )
            .order_by(RotationPlaytimeSession.started_at.asc(), RotationPlaytimeSession.id.asc())
            .execution_options(populate_existing=True)
        )
        rows = (await self._session.scalars(statement)).all()
        return tuple(to_playtime_session_record(row) for row in rows)

    async def start_session(self, payload: StartPlaytimeSessionInput) -> RotationPlaytimeSessionRecord:
        """Opens a second-accurate active playtime session inside a savepoint."""
        session_row = RotationPlaytimeSession(
            id=uuid4(),
            rotation_id=payload.rotation_id,
            server_id=payload.server_id,
            slot_id=payload.slot_id,
            user_id=payload.user_id,
            started_at=payload.started_at,
            ended_at=None,
            end_reason=None,
            created_at=payload.started_at,
        )
        try:
            async with self._session.begin_nested():
                self._session.add(session_row)
                await self._session.flush()
        except IntegrityError as err:
            if is_unique_violation(exc=err, constraint_name="uq_rotation_playtime_sessions_active_slot"):
                raise RotationPlaytimeSessionConflictError(
                    conflict_kind=RotationExclusivityConflictKind.SLOT,
                    slot_id=payload.slot_id,
                    user_id=payload.user_id,
                ) from err
            if is_unique_violation(exc=err, constraint_name="uq_rotation_playtime_sessions_active_server_user"):
                raise RotationPlaytimeSessionConflictError(
                    conflict_kind=RotationExclusivityConflictKind.SERVER_USER,
                    slot_id=payload.slot_id,
                    user_id=payload.user_id,
                ) from err
            if is_foreign_key_violation(exc=err, constraint_name="fk_rotation_playtime_sessions_rotation_slot"):
                # Check rotation existence first so a missing rotation always raises RotationNotFoundError
                # regardless of which composite FK PostgreSQL checks first.
                await require_rotation_in_server(
                    session=self._session,
                    server_id=payload.server_id,
                    rotation_id=payload.rotation_id,
                )
                raise RotationSlotNotFoundError(
                    slot_id=payload.slot_id,
                    rotation_id=payload.rotation_id,
                ) from err
            if is_foreign_key_violation(exc=err, constraint_name="fk_rotation_playtime_sessions_rotation_server"):
                raise RotationNotFoundError(rotation_id=payload.rotation_id) from err
            raise
        return to_playtime_session_record(session_row)

    async def close_session(self, payload: ClosePlaytimeSessionInput) -> RotationPlaytimeSessionRecord:
        """Atomically closes an active session and credits permanent totals once."""
        statement = (
            update(RotationPlaytimeSession)
            .where(
                RotationPlaytimeSession.id == payload.session_id,
                RotationPlaytimeSession.ended_at.is_(None),
            )
            .values(
                ended_at=payload.ended_at,
                end_reason=payload.end_reason,
            )
            .returning(RotationPlaytimeSession)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        closed = await self._session.scalar(statement)
        if closed is not None:
            record = to_playtime_session_record(closed)
            elapsed = record.elapsed_seconds(as_of_utc=payload.ended_at)
            if elapsed > 0:
                await self._increment_totals(
                    rotation_id=record.rotation_id,
                    seconds_by_user={record.user_id: elapsed},
                    updated_at=payload.ended_at,
                )
            return record

        # Only increment totals when we transitioned the row from active to closed;
        # already-closed rows return as-is to prevent double-counting.
        existing = await self._session.scalar(
            select(RotationPlaytimeSession)
            .where(RotationPlaytimeSession.id == payload.session_id)
            .execution_options(populate_existing=True)
        )
        if existing is None:
            raise RotationPlaytimeSessionNotFoundError(session_id=payload.session_id)
        return to_playtime_session_record(existing)

    async def close_all_for_rotation(
        self,
        *,
        rotation_id: UUID,
        ended_at: datetime,
        end_reason: RotationPlaytimeEndReason,
    ) -> tuple[RotationPlaytimeSessionRecord, ...]:
        """Bulk-closes all open sessions in `rotation_id` and credits permanent totals in one upsert."""
        normalized_ended_at = ensure_utc_datetime(ended_at)
        # Clamp ended_at >= started_at so sub-second clock skew or boundary races cannot trip ended_after_start.
        ended_at_expr = func.greatest(
            RotationPlaytimeSession.started_at,
            literal(normalized_ended_at, UTCDateTime()),
        )
        statement = (
            update(RotationPlaytimeSession)
            .where(
                RotationPlaytimeSession.rotation_id == rotation_id,
                RotationPlaytimeSession.ended_at.is_(None),
            )
            .values(
                ended_at=ended_at_expr,
                end_reason=end_reason,
            )
            .returning(RotationPlaytimeSession)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        rows = (await self._session.scalars(statement)).all()
        if not rows:
            return ()

        records = [to_playtime_session_record(row) for row in rows]
        records.sort(key=lambda record: (record.started_at, record.id))

        seconds_by_user: dict[int, int] = {}
        for record in records:
            elapsed = record.elapsed_seconds(as_of_utc=normalized_ended_at)
            if elapsed > 0:
                seconds_by_user[record.user_id] = seconds_by_user.get(record.user_id, 0) + elapsed

        await self._increment_totals(
            rotation_id=rotation_id,
            seconds_by_user=seconds_by_user,
            updated_at=normalized_ended_at,
        )
        return tuple(records)

    async def get_rolling_seconds(self, payload: GetRollingPlaytimeInput) -> dict[int, int]:
        """Sums whole playtime seconds per user overlapping `[window_start_utc, as_of_utc)`."""
        return await select_rolling_playtime_seconds(
            session=self._session,
            rotation_id=payload.rotation_id,
            window_start_utc=payload.window_start_utc,
            as_of_utc=payload.as_of_utc,
            user_ids=payload.user_ids,
        )

    async def get_totals(
        self,
        *,
        rotation_id: UUID,
        user_ids: tuple[int, ...] | None = None,
    ) -> tuple[RotationPlaytimeTotalRecord, ...]:
        """Returns permanent cumulative playtime totals ordered by descending seconds."""
        if user_ids is not None and not user_ids:
            return ()
        predicates: list[ColumnElement[bool]] = [RotationPlaytimeTotal.rotation_id == rotation_id]
        if user_ids is not None:
            predicates.append(RotationPlaytimeTotal.user_id.in_(user_ids))
        statement = (
            select(RotationPlaytimeTotal)
            .where(*predicates)
            .order_by(RotationPlaytimeTotal.total_seconds.desc(), RotationPlaytimeTotal.user_id.asc())
            .execution_options(populate_existing=True)
        )
        rows = (await self._session.scalars(statement)).all()
        return tuple(to_playtime_total_record(row) for row in rows)
