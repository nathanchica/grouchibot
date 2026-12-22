"""SQLAlchemy implementation of `RotationScheduleRepository`."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import ColumnElement, delete, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from data.common.errors import is_foreign_key_violation, is_unique_violation
from data.common.validators import ensure_utc_datetime
from data.rotation_v2.constants import RotationStatus
from data.rotation_v2.errors import (
    RotationBlockConflictError,
    RotationExclusivityConflictKind,
    RotationNotFoundError,
    RotationSlotNotFoundError,
)
from data.rotation_v2.grid import require_30m_grid
from data.rotation_v2.models import (
    Rotation,
    RotationBlock,
    RotationMember,
    RotationOptOut,
    RotationSlot,
    RotationTeam,
)
from data.rotation_v2.repositories.common import (
    require_rotation_in_server,
    select_rolling_playtime_seconds,
    to_block_record,
    to_member_record,
    to_opt_out_record,
    to_rotation_record,
    to_slot_record,
    to_team_record,
)
from data.rotation_v2.types import (
    RotationBlockRecord,
    RotationOptOutRecord,
    RotationSchedulingSnapshot,
    RotationSlotRecord,
)
from data.rotation_v2.validators import (
    DeleteBlocksFromInput,
    DeleteBlocksInput,
    DeleteOptOutsInput,
    DeleteUserBlocksFromInput,
    GetBlocksInput,
    GetSchedulingSnapshotInput,
    RecordOptOutsInput,
    UpdateBlocksStateInput,
    UpsertBlocksInput,
)


class SqlAlchemyRotationScheduleRepository:
    """Thin SQLAlchemy persistence repository for 30-minute blocks and player opt-outs."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _find_block_user_conflict(self, *, payload: UpsertBlocksInput) -> RotationBlockConflictError:
        """Identifies the first existing row causing a `uq_rotation_blocks_server_user_block` collision."""
        user_block_pairs = [(block.user_id, block.block_start_utc) for block in payload.blocks]
        target_slot_by_pair = {(block.user_id, block.block_start_utc): block.slot_id for block in payload.blocks}
        statement = (
            select(RotationBlock)
            .where(
                RotationBlock.server_id == payload.server_id,
                tuple_(RotationBlock.user_id, RotationBlock.block_start_utc).in_(user_block_pairs),
            )
            .order_by(RotationBlock.block_start_utc.asc(), RotationBlock.slot_id.asc())
            .execution_options(populate_existing=True)
        )
        rows = (await self._session.scalars(statement)).all()
        for existing in rows:
            pair = (int(existing.user_id), ensure_utc_datetime(existing.block_start_utc))
            if existing.slot_id != target_slot_by_pair.get(pair):
                return RotationBlockConflictError(
                    block_start_utc=pair[1],
                    conflict_kind=RotationExclusivityConflictKind.SERVER_USER,
                    user_id=pair[0],
                    slot_id=existing.slot_id,
                    conflict_rotation_id=existing.rotation_id,
                    constraint_name="uq_rotation_blocks_server_user_block",
                )
        fallback = payload.blocks[0]
        return RotationBlockConflictError(
            block_start_utc=fallback.block_start_utc,
            conflict_kind=RotationExclusivityConflictKind.SERVER_USER,
            user_id=fallback.user_id,
            slot_id=fallback.slot_id,
            conflict_rotation_id=payload.rotation_id,
            constraint_name="uq_rotation_blocks_server_user_block",
        )

    async def _find_missing_slot_id(self, *, payload: UpsertBlocksInput) -> UUID:
        """Returns the first slot ID in `payload.blocks` that does not exist in `payload.rotation_id`."""
        requested_slot_ids = tuple(dict.fromkeys(block.slot_id for block in payload.blocks))
        statement = select(RotationSlot.id).where(
            RotationSlot.rotation_id == payload.rotation_id,
            RotationSlot.id.in_(requested_slot_ids),
        )
        existing_ids = set((await self._session.scalars(statement)).all())
        for slot_id in requested_slot_ids:
            if slot_id not in existing_ids:
                return slot_id
        return requested_slot_ids[0]

    async def _find_missing_opt_out_rotation_id(self, *, payload: RecordOptOutsInput) -> UUID:
        """Returns the first rotation ID in `payload.opt_outs` that does not exist."""
        unique_rotation_ids = tuple(dict.fromkeys(opt_out.rotation_id for opt_out in payload.opt_outs))
        if len(unique_rotation_ids) == 1:
            return unique_rotation_ids[0]
        statement = select(Rotation.id).where(Rotation.id.in_(unique_rotation_ids))
        existing_ids = set((await self._session.scalars(statement)).all())
        for rotation_id in unique_rotation_ids:
            if rotation_id not in existing_ids:
                return rotation_id
        return unique_rotation_ids[0]

    async def get_blocks(self, payload: GetBlocksInput) -> tuple[RotationBlockRecord, ...]:
        """Loads blocks overlapping `[start_utc, end_utc)` for a rotation with optional team/slot/user filters."""
        predicates: list[ColumnElement[bool]] = [
            RotationBlock.rotation_id == payload.rotation_id,
            RotationBlock.server_id == payload.server_id,
            RotationBlock.block_start_utc >= payload.start_utc,
            RotationBlock.block_start_utc < payload.end_utc,
        ]
        if payload.slot_id is not None:
            predicates.append(RotationBlock.slot_id == payload.slot_id)
        if payload.user_id is not None:
            predicates.append(RotationBlock.user_id == payload.user_id)
        statement = select(RotationBlock)
        if payload.team_id is not None:
            # Join slots when filtering by team so multi-team schedule views avoid fetching unused teams.
            statement = statement.join(
                RotationSlot,
                (RotationSlot.id == RotationBlock.slot_id) & (RotationSlot.rotation_id == payload.rotation_id),
            )
            predicates.append(RotationSlot.team_id == payload.team_id)
        statement = (
            statement.where(*predicates)
            .order_by(RotationBlock.block_start_utc.asc(), RotationBlock.slot_id.asc())
            .execution_options(populate_existing=True)
        )
        rows = (await self._session.scalars(statement)).all()
        return tuple(to_block_record(row) for row in rows)

    async def get_user_server_blocks(
        self,
        *,
        server_id: int,
        user_id: int,
        start_utc: datetime,
        end_utc: datetime,
    ) -> tuple[RotationBlockRecord, ...]:
        """Loads a user's blocks across all rotations in `server_id` within `[start_utc, end_utc)`."""
        start = require_30m_grid(value=start_utc, field_name="start_utc")
        end = require_30m_grid(value=end_utc, field_name="end_utc")
        if end < start:
            raise ValueError("end_utc must be on or after start_utc")
        if end == start:
            return ()
        statement = (
            select(RotationBlock)
            .where(
                RotationBlock.server_id == server_id,
                RotationBlock.user_id == user_id,
                RotationBlock.block_start_utc >= start,
                RotationBlock.block_start_utc < end,
            )
            .order_by(RotationBlock.block_start_utc.asc(), RotationBlock.slot_id.asc())
            .execution_options(populate_existing=True)
        )
        rows = (await self._session.scalars(statement)).all()
        return tuple(to_block_record(row) for row in rows)

    async def get_scheduling_snapshot(self, payload: GetSchedulingSnapshotInput) -> RotationSchedulingSnapshot:
        """Batch-loads rotation structure, roster, blocks, opt-outs, and rolling 7-day playtime."""
        rotation = await self._session.scalar(
            select(Rotation)
            .where(Rotation.id == payload.rotation_id, Rotation.server_id == payload.server_id)
            .execution_options(populate_existing=True)
        )
        if rotation is None:
            raise RotationNotFoundError(rotation_id=payload.rotation_id)

        team_rows = (
            await self._session.scalars(
                select(RotationTeam)
                .where(RotationTeam.rotation_id == payload.rotation_id)
                .order_by(RotationTeam.sort_order.asc(), RotationTeam.id.asc())
                .execution_options(populate_existing=True)
            )
        ).all()

        slots: tuple[RotationSlotRecord, ...] = ()
        if team_rows:
            slot_rows = (
                await self._session.scalars(
                    select(RotationSlot)
                    .join(RotationTeam, RotationTeam.id == RotationSlot.team_id)
                    .where(RotationSlot.rotation_id == payload.rotation_id)
                    .options(selectinload(RotationSlot.priorities))
                    .order_by(
                        RotationTeam.sort_order.asc(),
                        RotationTeam.id.asc(),
                        RotationSlot.sort_order.asc(),
                        RotationSlot.id.asc(),
                    )
                    .execution_options(populate_existing=True)
                )
            ).all()
            slots = tuple(to_slot_record(row) for row in slot_rows)

        member_rows = (
            await self._session.scalars(
                select(RotationMember)
                .where(RotationMember.rotation_id == payload.rotation_id)
                .order_by(
                    RotationMember.joined_at.asc(),
                    RotationMember.sort_order.asc(),
                    RotationMember.user_id.asc(),
                )
                .execution_options(populate_existing=True)
            )
        ).all()

        rotation_block_rows = (
            await self._session.scalars(
                select(RotationBlock)
                .where(
                    RotationBlock.rotation_id == payload.rotation_id,
                    RotationBlock.server_id == payload.server_id,
                    RotationBlock.block_start_utc >= payload.window_start_utc,
                    RotationBlock.block_start_utc < payload.window_end_utc,
                )
                .order_by(RotationBlock.block_start_utc.asc(), RotationBlock.slot_id.asc())
                .execution_options(populate_existing=True)
            )
        ).all()

        other_block_rows = (
            await self._session.scalars(
                select(RotationBlock)
                .join(Rotation, Rotation.id == RotationBlock.rotation_id)
                .where(
                    RotationBlock.server_id == payload.server_id,
                    RotationBlock.rotation_id != payload.rotation_id,
                    Rotation.server_id == payload.server_id,
                    Rotation.status == RotationStatus.RUNNING,
                    RotationBlock.block_start_utc >= payload.window_start_utc,
                    RotationBlock.block_start_utc < payload.window_end_utc,
                )
                .order_by(RotationBlock.block_start_utc.asc(), RotationBlock.slot_id.asc())
                .execution_options(populate_existing=True)
            )
        ).all()

        opt_out_rows = (
            await self._session.scalars(
                select(RotationOptOut)
                .where(
                    RotationOptOut.rotation_id == payload.rotation_id,
                    RotationOptOut.block_start_utc >= payload.window_start_utc,
                    RotationOptOut.block_start_utc < payload.window_end_utc,
                )
                .order_by(RotationOptOut.block_start_utc.asc(), RotationOptOut.user_id.asc())
                .execution_options(populate_existing=True)
            )
        ).all()

        rolling = await select_rolling_playtime_seconds(
            session=self._session,
            rotation_id=payload.rotation_id,
            window_start_utc=payload.history_start_utc,
            as_of_utc=payload.as_of_utc,
        )

        return RotationSchedulingSnapshot(
            rotation=to_rotation_record(rotation),
            teams=tuple(to_team_record(row) for row in team_rows),
            slots=slots,
            members=tuple(to_member_record(row) for row in member_rows),
            rotation_blocks=tuple(to_block_record(row) for row in rotation_block_rows),
            other_running_server_blocks=tuple(to_block_record(row) for row in other_block_rows),
            opt_outs=tuple(to_opt_out_record(row) for row in opt_out_rows),
            rolling_7d_playtime_seconds=tuple(sorted(rolling.items())),
        )

    async def upsert_blocks(self, payload: UpsertBlocksInput) -> tuple[RotationBlockRecord, ...]:
        """Atomically inserts or updates a batch of 30-minute blocks via `ON CONFLICT DO UPDATE`."""
        values = [
            {
                "slot_id": block.slot_id,
                "block_start_utc": block.block_start_utc,
                "rotation_id": payload.rotation_id,
                "server_id": payload.server_id,
                "user_id": block.user_id,
                "source": block.source,
                "state": block.state,
                "starts_new_stint": block.starts_new_stint,
                "created_at": payload.curr_time,
                "updated_at": payload.curr_time,
            }
            for block in payload.blocks
        ]
        insert_stmt = pg_insert(RotationBlock).values(values)
        # Include rotation_id and server_id in the update clause so composite FKs are re-verified on conflict.
        upsert_stmt = (
            insert_stmt.on_conflict_do_update(
                index_elements=[RotationBlock.slot_id, RotationBlock.block_start_utc],
                set_={
                    "rotation_id": insert_stmt.excluded.rotation_id,
                    "server_id": insert_stmt.excluded.server_id,
                    "user_id": insert_stmt.excluded.user_id,
                    "source": insert_stmt.excluded.source,
                    "state": insert_stmt.excluded.state,
                    "starts_new_stint": insert_stmt.excluded.starts_new_stint,
                    "updated_at": insert_stmt.excluded.updated_at,
                },
            )
            .returning(RotationBlock)
            .execution_options(populate_existing=True)
        )
        try:
            async with self._session.begin_nested():
                rows = (await self._session.scalars(upsert_stmt)).all()
        except IntegrityError as err:
            if is_unique_violation(exc=err, constraint_name="uq_rotation_blocks_server_user_block"):
                raise await self._find_block_user_conflict(payload=payload) from err
            if is_unique_violation(exc=err, constraint_name="pk_rotation_blocks"):
                first = payload.blocks[0]
                raise RotationBlockConflictError(
                    block_start_utc=first.block_start_utc,
                    conflict_kind=RotationExclusivityConflictKind.SLOT,
                    user_id=first.user_id,
                    slot_id=first.slot_id,
                    conflict_rotation_id=payload.rotation_id,
                    constraint_name="pk_rotation_blocks",
                ) from err
            if is_foreign_key_violation(exc=err, constraint_name="fk_rotation_blocks_rotation_server"):
                raise RotationNotFoundError(rotation_id=payload.rotation_id) from err
            if is_foreign_key_violation(exc=err, constraint_name="fk_rotation_blocks_rotation_slot"):
                # Check rotation existence first so a missing rotation always raises RotationNotFoundError
                # regardless of which composite FK PostgreSQL checks first.
                await require_rotation_in_server(
                    session=self._session,
                    server_id=payload.server_id,
                    rotation_id=payload.rotation_id,
                )
                missing_slot_id = await self._find_missing_slot_id(payload=payload)
                raise RotationSlotNotFoundError(
                    slot_id=missing_slot_id,
                    rotation_id=payload.rotation_id,
                ) from err
            raise
        records = [to_block_record(row) for row in rows]
        records.sort(key=lambda record: (record.block_start_utc, record.slot_id))
        return tuple(records)

    async def delete_blocks(self, payload: DeleteBlocksInput) -> tuple[RotationBlockRecord, ...]:
        """Deletes specific discrete blocks from one slot and returns the deleted records."""
        statement = (
            delete(RotationBlock)
            .where(
                RotationBlock.rotation_id == payload.rotation_id,
                RotationBlock.server_id == payload.server_id,
                RotationBlock.slot_id == payload.slot_id,
                RotationBlock.block_start_utc.in_(payload.block_starts_utc),
            )
            .returning(RotationBlock)
            .execution_options(synchronize_session=False)
        )
        rows = (await self._session.scalars(statement)).all()
        records = [to_block_record(row) for row in rows]
        records.sort(key=lambda record: (record.block_start_utc, record.slot_id))
        return tuple(records)

    async def delete_blocks_from(self, payload: DeleteBlocksFromInput) -> int:
        """Deletes all blocks in a rotation starting at or after `payload.from_utc`."""
        statement = (
            delete(RotationBlock)
            .where(
                RotationBlock.rotation_id == payload.rotation_id,
                RotationBlock.server_id == payload.server_id,
                RotationBlock.block_start_utc >= payload.from_utc,
            )
            .execution_options(synchronize_session=False)
        )
        result = await self._session.execute(statement)
        return int(getattr(result, "rowcount", 0) or 0)

    async def delete_user_blocks_from(self, payload: DeleteUserBlocksFromInput) -> tuple[RotationBlockRecord, ...]:
        """Deletes one user's blocks starting at or after `payload.from_utc` and returns deleted rows."""
        statement = (
            delete(RotationBlock)
            .where(
                RotationBlock.rotation_id == payload.rotation_id,
                RotationBlock.server_id == payload.server_id,
                RotationBlock.user_id == payload.user_id,
                RotationBlock.block_start_utc >= payload.from_utc,
            )
            .returning(RotationBlock)
            .execution_options(synchronize_session=False)
        )
        rows = (await self._session.scalars(statement)).all()
        records = [to_block_record(row) for row in rows]
        records.sort(key=lambda record: (record.block_start_utc, record.slot_id))
        return tuple(records)

    async def update_blocks_state(self, payload: UpdateBlocksStateInput) -> tuple[RotationBlockRecord, ...]:
        """Transitions the state of specific slot blocks and returns the updated records."""
        statement = (
            update(RotationBlock)
            .where(
                RotationBlock.rotation_id == payload.rotation_id,
                RotationBlock.server_id == payload.server_id,
                RotationBlock.slot_id == payload.slot_id,
                RotationBlock.block_start_utc.in_(payload.block_starts_utc),
            )
            .values(
                state=payload.new_state,
                updated_at=payload.curr_time,
            )
            .returning(RotationBlock)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        rows = (await self._session.scalars(statement)).all()
        records = [to_block_record(row) for row in rows]
        records.sort(key=lambda record: (record.block_start_utc, record.slot_id))
        return tuple(records)

    async def list_opt_outs(
        self,
        *,
        rotation_id: UUID,
        start_utc: datetime,
        end_utc: datetime,
        user_id: int | None = None,
    ) -> tuple[RotationOptOutRecord, ...]:
        """Lists per-block opt-outs overlapping `[start_utc, end_utc)` for a rotation."""
        start = require_30m_grid(value=start_utc, field_name="start_utc")
        end = require_30m_grid(value=end_utc, field_name="end_utc")
        if end < start:
            raise ValueError("end_utc must be on or after start_utc")
        if end == start:
            return ()
        predicates: list[ColumnElement[bool]] = [
            RotationOptOut.rotation_id == rotation_id,
            RotationOptOut.block_start_utc >= start,
            RotationOptOut.block_start_utc < end,
        ]
        if user_id is not None:
            predicates.append(RotationOptOut.user_id == user_id)
        statement = (
            select(RotationOptOut)
            .where(*predicates)
            .order_by(RotationOptOut.block_start_utc.asc(), RotationOptOut.user_id.asc())
            .execution_options(populate_existing=True)
        )
        rows = (await self._session.scalars(statement)).all()
        return tuple(to_opt_out_record(row) for row in rows)

    async def record_opt_outs(self, payload: RecordOptOutsInput) -> int:
        """Inserts discrete per-block opt-outs idempotently and returns inserted row count."""
        rows = [
            {
                "rotation_id": opt_out.rotation_id,
                "user_id": opt_out.user_id,
                "block_start_utc": opt_out.block_start_utc,
                "reason": opt_out.reason,
                "created_at": payload.curr_time,
            }
            for opt_out in payload.opt_outs
        ]
        statement = (
            pg_insert(RotationOptOut)
            .values(rows)
            .on_conflict_do_nothing(
                index_elements=[
                    RotationOptOut.rotation_id,
                    RotationOptOut.user_id,
                    RotationOptOut.block_start_utc,
                ]
            )
        )
        try:
            async with self._session.begin_nested():
                result = await self._session.execute(statement)
        except IntegrityError as err:
            if is_foreign_key_violation(exc=err):
                missing_rotation_id = await self._find_missing_opt_out_rotation_id(payload=payload)
                raise RotationNotFoundError(rotation_id=missing_rotation_id) from err
            raise
        return int(getattr(result, "rowcount", 0) or 0)

    async def delete_opt_outs(self, payload: DeleteOptOutsInput) -> int:
        """Clears opt-outs matching the payload's blocks and optional reason filter."""
        predicates: list[ColumnElement[bool]] = [
            RotationOptOut.rotation_id == payload.rotation_id,
            RotationOptOut.user_id == payload.user_id,
            RotationOptOut.block_start_utc.in_(payload.block_starts_utc),
        ]
        if payload.reasons is not None:
            predicates.append(RotationOptOut.reason.in_(payload.reasons))
        statement = delete(RotationOptOut).where(*predicates).execution_options(synchronize_session=False)
        result = await self._session.execute(statement)
        return int(getattr(result, "rowcount", 0) or 0)
