"""SQLAlchemy implementation of `RotationRosterRepository`."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import ColumnElement, case, delete, exists, func, literal, select, union_all
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.errors import is_foreign_key_violation
from data.common.pagination import compute_page_bounds
from data.common.validators import ensure_utc_datetime, validate_positive_snowflake
from data.rotation_v2.constants import RotationStatus
from data.rotation_v2.errors import RotationNotFoundError
from data.rotation_v2.grid import floor_30m
from data.rotation_v2.models import Rotation, RotationBlock, RotationLeader, RotationMember
from data.rotation_v2.repositories.common import (
    ensure_optional_utc,
    require_rotation_in_server,
    to_leader_record,
    to_member_record,
)
from data.rotation_v2.types import (
    RosterBatchResult,
    RotationLeaderRecord,
    RotationMemberRecord,
    RotationMembersPage,
    ServerRotationMemberRef,
    UserRotationMembershipRef,
)
from data.rotation_v2.validators import ListRotationMembersInput, RosterUsersInput


def _partition_batch_result(
    *,
    rotation_id: UUID,
    requested_user_ids: tuple[int, ...],
    changed_ids: set[int],
) -> RosterBatchResult:
    """Splits requested user IDs into changed and skipped tuples preserving request order."""
    changed = tuple(uid for uid in requested_user_ids if uid in changed_ids)
    skipped = tuple(uid for uid in requested_user_ids if uid not in changed_ids)
    return RosterBatchResult(
        rotation_id=rotation_id,
        changed_user_ids=changed,
        skipped_user_ids=skipped,
    )


class SqlAlchemyRotationRosterRepository:
    """Thin SQLAlchemy persistence repository for rotation leaders and roster members."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _add_user_rows(
        self,
        *,
        payload: RosterUsersInput,
        model: type[RotationLeader] | type[RotationMember],
        timestamp_column: Literal["promoted_at", "joined_at"],
    ) -> RosterBatchResult:
        """Inserts leader or roster rows idempotently and partitions changed vs. skipped IDs."""
        await require_rotation_in_server(
            session=self._session,
            server_id=payload.server_id,
            rotation_id=payload.rotation_id,
        )
        rows = [
            {
                "rotation_id": payload.rotation_id,
                "user_id": uid,
                timestamp_column: payload.curr_time,
            }
            for uid in payload.user_ids
        ]
        statement = (
            pg_insert(model)
            .values(rows)
            .on_conflict_do_nothing(index_elements=[model.rotation_id, model.user_id])
            .returning(model.user_id)
        )
        try:
            # Savepoint prevents a concurrent rotation delete from poisoning the outer transaction.
            async with self._session.begin_nested():
                inserted_ids = {int(uid) for uid in (await self._session.scalars(statement)).all()}
        except IntegrityError as err:
            if is_foreign_key_violation(exc=err):
                raise RotationNotFoundError(rotation_id=payload.rotation_id) from err
            raise
        return _partition_batch_result(
            rotation_id=payload.rotation_id,
            requested_user_ids=payload.user_ids,
            changed_ids=inserted_ids,
        )

    async def count_leaders(self, *, rotation_id: UUID) -> int:
        """Counts leader rows belonging to `rotation_id`."""
        statement = select(func.count()).select_from(RotationLeader).where(RotationLeader.rotation_id == rotation_id)
        return int((await self._session.scalar(statement)) or 0)

    async def list_leaders(self, *, rotation_id: UUID) -> tuple[RotationLeaderRecord, ...]:
        """Lists all leaders for `rotation_id` in deterministic promotion order."""
        statement = (
            select(RotationLeader)
            .where(RotationLeader.rotation_id == rotation_id)
            .order_by(
                RotationLeader.promoted_at.asc(),
                RotationLeader.sort_order.asc(),
                RotationLeader.user_id.asc(),
            )
            .execution_options(populate_existing=True)
        )
        rows = (await self._session.scalars(statement)).all()
        return tuple(to_leader_record(row) for row in rows)

    async def add_leaders(self, payload: RosterUsersInput) -> RosterBatchResult:
        """Inserts new leaders idempotently and reports changed vs. already-present users."""
        return await self._add_user_rows(
            payload=payload,
            model=RotationLeader,
            timestamp_column="promoted_at",
        )

    async def remove_leaders(self, payload: RosterUsersInput) -> RosterBatchResult:
        """Deletes matching leader rows and reports changed vs. absent users."""
        await require_rotation_in_server(
            session=self._session,
            server_id=payload.server_id,
            rotation_id=payload.rotation_id,
        )
        statement = (
            delete(RotationLeader)
            .where(
                RotationLeader.rotation_id == payload.rotation_id,
                RotationLeader.user_id.in_(payload.user_ids),
            )
            .returning(RotationLeader.user_id)
            .execution_options(synchronize_session=False)
        )
        deleted_ids = {int(uid) for uid in (await self._session.scalars(statement)).all()}
        return _partition_batch_result(
            rotation_id=payload.rotation_id,
            requested_user_ids=payload.user_ids,
            changed_ids=deleted_ids,
        )

    async def count_members(self, *, rotation_id: UUID) -> int:
        """Counts playing roster members belonging to `rotation_id`."""
        statement = select(func.count()).select_from(RotationMember).where(RotationMember.rotation_id == rotation_id)
        return int((await self._session.scalar(statement)) or 0)

    async def list_members_page(self, payload: ListRotationMembersInput) -> RotationMembersPage:
        """Returns a paginated slice of roster members scoped to `payload.server_id`."""
        base_filters = (
            RotationMember.rotation_id == payload.rotation_id,
            Rotation.server_id == payload.server_id,
        )
        count_stmt = (
            select(func.count())
            .select_from(RotationMember)
            .join(Rotation, Rotation.id == RotationMember.rotation_id)
            .where(*base_filters)
        )
        total_count = int((await self._session.scalar(count_stmt)) or 0)
        bounds = compute_page_bounds(
            total_count=total_count,
            page=payload.page,
            page_size=payload.page_size,
        )
        if bounds.total_count == 0:
            return RotationMembersPage(
                members=(),
                page=bounds.page,
                page_size=bounds.page_size,
                total_count=0,
                total_pages=bounds.total_pages,
            )

        statement = (
            select(RotationMember)
            .join(Rotation, Rotation.id == RotationMember.rotation_id)
            .where(*base_filters)
            .execution_options(populate_existing=True)
        )
        if payload.leaders_first:
            # Sort leaders ahead of non-leaders while preserving deterministic join order within each group.
            statement = statement.outerjoin(
                RotationLeader,
                (RotationLeader.rotation_id == RotationMember.rotation_id)
                & (RotationLeader.user_id == RotationMember.user_id),
            ).order_by(
                case((RotationLeader.user_id.is_not(None), 0), else_=1).asc(),
                RotationMember.joined_at.asc(),
                RotationMember.sort_order.asc(),
                RotationMember.user_id.asc(),
            )
        else:
            statement = statement.order_by(
                RotationMember.joined_at.asc(),
                RotationMember.sort_order.asc(),
                RotationMember.user_id.asc(),
            )
        statement = statement.offset(bounds.offset).limit(bounds.page_size)
        rows = (await self._session.scalars(statement)).all()
        return RotationMembersPage(
            members=tuple(to_member_record(row) for row in rows),
            page=bounds.page,
            page_size=bounds.page_size,
            total_count=bounds.total_count,
            total_pages=bounds.total_pages,
        )

    async def list_all_members(self, *, rotation_id: UUID) -> tuple[RotationMemberRecord, ...]:
        """Lists all playing roster members for `rotation_id` in deterministic join order."""
        statement = (
            select(RotationMember)
            .where(RotationMember.rotation_id == rotation_id)
            .order_by(
                RotationMember.joined_at.asc(),
                RotationMember.sort_order.asc(),
                RotationMember.user_id.asc(),
            )
            .execution_options(populate_existing=True)
        )
        rows = (await self._session.scalars(statement)).all()
        return tuple(to_member_record(row) for row in rows)

    async def add_members(self, payload: RosterUsersInput) -> RosterBatchResult:
        """Inserts new roster members idempotently and reports changed vs. already-present users."""
        return await self._add_user_rows(
            payload=payload,
            model=RotationMember,
            timestamp_column="joined_at",
        )

    async def remove_member(self, *, server_id: int, rotation_id: UUID, user_id: int) -> bool:
        """Deletes one roster member row scoped to `server_id` (FK cascades slot priorities)."""
        statement = (
            delete(RotationMember)
            .where(
                RotationMember.rotation_id == rotation_id,
                RotationMember.user_id == user_id,
                exists().where(
                    Rotation.id == rotation_id,
                    Rotation.server_id == server_id,
                ),
            )
            .execution_options(synchronize_session=False)
        )
        result = await self._session.execute(statement)
        return int(getattr(result, "rowcount", 0) or 0) > 0

    async def list_user_memberships(
        self,
        *,
        user_id: int,
        curr_time: datetime,
        server_id: int | None = None,
    ) -> tuple[UserRotationMembershipRef, ...]:
        """Lists rotations where `user_id` is on the roster or holds active/future blocks."""
        active_block_start = floor_30m(ts=ensure_utc_datetime(curr_time))

        member_branch = select(
            RotationMember.rotation_id.label("rotation_id"),
            literal(True).label("is_member"),
            literal(False).label("has_blocks"),
        ).where(RotationMember.user_id == user_id)

        block_predicates: list[ColumnElement[bool]] = [
            RotationBlock.user_id == user_id,
            RotationBlock.block_start_utc >= active_block_start,
        ]
        if server_id is not None:
            block_predicates.append(RotationBlock.server_id == server_id)

        block_branch = select(
            RotationBlock.rotation_id.label("rotation_id"),
            literal(False).label("is_member"),
            literal(True).label("has_blocks"),
        ).where(*block_predicates)

        # Combine roster and block references into one pass per rotation using bool_or.
        combined = union_all(member_branch, block_branch).subquery()
        aggregated = (
            select(
                combined.c.rotation_id.label("rotation_id"),
                func.bool_or(combined.c.is_member).label("is_roster_member"),
                func.bool_or(combined.c.has_blocks).label("has_active_or_future_blocks"),
            )
            .group_by(combined.c.rotation_id)
            .subquery()
        )

        statement = select(
            Rotation.server_id,
            Rotation.id,
            Rotation.status,
            Rotation.started_at,
            aggregated.c.is_roster_member,
            aggregated.c.has_active_or_future_blocks,
        ).join(aggregated, aggregated.c.rotation_id == Rotation.id)
        if server_id is not None:
            statement = statement.where(Rotation.server_id == server_id)
        statement = statement.order_by(
            Rotation.server_id.asc(),
            Rotation.started_at.asc().nulls_last(),
            Rotation.id.asc(),
        )

        rows = (await self._session.execute(statement)).all()
        return tuple(
            UserRotationMembershipRef(
                server_id=int(row.server_id),
                rotation_id=row.id,
                status=row.status,
                is_roster_member=bool(row.is_roster_member),
                has_active_or_future_blocks=bool(row.has_active_or_future_blocks),
                started_at=ensure_optional_utc(row.started_at),
            )
            for row in rows
        )

    async def list_server_roster_members(
        self,
        *,
        server_id: int,
    ) -> tuple[ServerRotationMemberRef, ...]:
        """Lists all roster members across rotations in `server_id` ordered by rotation start time."""
        validate_positive_snowflake(value=server_id, field_name="server_id")
        statement = (
            select(
                Rotation.id,
                RotationMember.user_id,
                Rotation.status,
                Rotation.started_at,
            )
            .join(RotationMember, RotationMember.rotation_id == Rotation.id)
            .where(Rotation.server_id == server_id)
            .order_by(
                Rotation.started_at.asc().nulls_last(),
                Rotation.id.asc(),
                RotationMember.user_id.asc(),
            )
        )
        rows = (await self._session.execute(statement)).all()
        return tuple(
            ServerRotationMemberRef(
                rotation_id=row.id,
                user_id=int(row.user_id),
                status=row.status,
                started_at=ensure_optional_utc(row.started_at),
            )
            for row in rows
        )

    async def list_server_running_block_holders(
        self,
        *,
        server_id: int,
        curr_time: datetime,
    ) -> tuple[tuple[UUID, int], ...]:
        """Lists distinct `(rotation_id, user_id)` pairs holding active/future blocks on running rotations."""
        validate_positive_snowflake(value=server_id, field_name="server_id")
        active_block_start = floor_30m(ts=ensure_utc_datetime(curr_time))
        statement = (
            select(
                RotationBlock.rotation_id,
                RotationBlock.user_id,
            )
            .distinct()
            .join(Rotation, Rotation.id == RotationBlock.rotation_id)
            .where(
                RotationBlock.server_id == server_id,
                RotationBlock.block_start_utc >= active_block_start,
                Rotation.server_id == server_id,
                Rotation.status == RotationStatus.RUNNING,
            )
            .order_by(
                RotationBlock.rotation_id.asc(),
                RotationBlock.user_id.asc(),
            )
        )
        rows = (await self._session.execute(statement)).all()
        return tuple((row.rotation_id, int(row.user_id)) for row in rows)
