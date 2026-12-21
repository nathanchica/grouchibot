"""SQLAlchemy implementation of `RotationRepository`."""

from datetime import datetime
from typing import Any, NoReturn
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, delete, exists, func, literal, literal_column, select, update
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.errors import is_unique_violation
from data.common.pagination import compute_page_bounds
from data.common.validators import ensure_utc_datetime, validate_positive_snowflake
from data.rotation_v2.constants import RotationBlockState, RotationStatus
from data.rotation_v2.errors import (
    RotationAliasAlreadyExistsError,
    RotationChannelAlreadyBoundError,
    RotationNotFoundError,
    RotationRoleAlreadyAssignedError,
)
from data.rotation_v2.grid import floor_30m
from data.rotation_v2.models import (
    Rotation,
    RotationBlock,
    RotationLeader,
    RotationMember,
    RotationSlot,
    RotationSlotPriority,
    RotationTeam,
)
from data.rotation_v2.repositories.common import (
    ensure_optional_utc,
    escape_like_pattern,
    to_rotation_record,
)
from data.rotation_v2.types import (
    CachedRotationChannelBinding,
    RotationListEntry,
    RotationListPage,
    RotationRecord,
    RotationSlotSummary,
    RotationSummary,
    RotationTeamSummary,
    RunningRotationRef,
)
from data.rotation_v2.validators import (
    CreateRotationInput,
    GetRotationInput,
    ListRotationsInput,
    SetRotationHorizonInput,
    SetRotationStatusInput,
    UpdateRotationInput,
)
from utils.types import UnsetType


def _rotation_lookup_filters(payload: GetRotationInput) -> list[ColumnElement[bool]]:
    """Builds SQLAlchemy WHERE predicates matching the single validated selector on `payload`."""
    if payload.rotation_id is not None:
        filters: list[ColumnElement[bool]] = [Rotation.id == payload.rotation_id]
        if payload.server_id is not None:
            filters.append(Rotation.server_id == payload.server_id)
        return filters
    if payload.alias is not None:
        return [
            Rotation.server_id == payload.server_id,
            Rotation.alias == payload.alias,
        ]
    return [
        Rotation.server_id == payload.server_id,
        Rotation.channel_id == payload.channel_id,
    ]


def _rotation_list_filters(payload: ListRotationsInput) -> list[ColumnElement[bool]]:
    """Builds WHERE predicates for server rotation listing queries."""
    filters: list[ColumnElement[bool]] = [Rotation.server_id == payload.server_id]
    if payload.alias_prefix:
        escaped = escape_like_pattern(value=payload.alias_prefix)
        filters.append(Rotation.alias.like(f"{escaped}%", escape="\\"))
    if payload.status is not None:
        filters.append(Rotation.status == payload.status)
    return filters


def _leader_ids_subquery() -> Any:
    """Correlated scalar subquery aggregating leader IDs in deterministic promotion order."""
    return (
        select(
            func.array_agg(
                aggregate_order_by(
                    RotationLeader.user_id,
                    RotationLeader.promoted_at.asc(),
                    RotationLeader.sort_order.asc(),
                    RotationLeader.user_id.asc(),
                )
            )
        )
        .where(RotationLeader.rotation_id == Rotation.id)
        .correlate(Rotation)
        .scalar_subquery()
    )


def _member_count_subquery() -> Any:
    """Correlated scalar subquery counting roster members for a rotation."""
    return (
        select(func.count())
        .select_from(RotationMember)
        .where(RotationMember.rotation_id == Rotation.id)
        .correlate(Rotation)
        .scalar_subquery()
    )


def _team_count_subquery() -> Any:
    """Correlated scalar subquery counting teams for a rotation."""
    return (
        select(func.count())
        .select_from(RotationTeam)
        .where(RotationTeam.rotation_id == Rotation.id)
        .correlate(Rotation)
        .scalar_subquery()
    )


def _slot_count_subquery() -> Any:
    """Correlated scalar subquery counting slots across all teams in a rotation."""
    return (
        select(func.count())
        .select_from(RotationSlot)
        .where(RotationSlot.rotation_id == Rotation.id)
        .correlate(Rotation)
        .scalar_subquery()
    )


def _slot_priority_count_subquery() -> Any:
    """Correlated scalar subquery counting priority members configured on a slot."""
    return (
        select(func.count())
        .select_from(RotationSlotPriority)
        .where(RotationSlotPriority.slot_id == RotationSlot.id)
        .correlate(RotationSlot)
        .scalar_subquery()
    )


class SqlAlchemyRotationRepository:
    """Thin SQLAlchemy persistence repository for `rotations` records."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _find_channel_owner_alias(
        self,
        *,
        server_id: int,
        channel_id: int,
        exclude_rotation_id: UUID | None = None,
    ) -> str | None:
        """Looks up the alias currently holding `(server_id, channel_id)` after a unique violation."""
        predicates: list[ColumnElement[bool]] = [
            Rotation.server_id == server_id,
            Rotation.channel_id == channel_id,
        ]
        if exclude_rotation_id is not None:
            predicates.append(Rotation.id != exclude_rotation_id)
        statement = select(Rotation.alias).where(*predicates)
        return await self._session.scalar(statement)

    async def _translate_write_integrity_error(
        self,
        *,
        err: IntegrityError,
        server_id: int,
        alias: str | None,
        channel_id: int | None,
        role_id: int | None,
        exclude_rotation_id: UUID | None = None,
    ) -> NoReturn:
        """Maps PostgreSQL unique constraint violations on `rotations` to typed data errors."""
        if alias is not None and is_unique_violation(exc=err, constraint_name="uq_rotations_server_id_alias"):
            raise RotationAliasAlreadyExistsError(server_id=server_id, alias=alias) from err
        if channel_id is not None and is_unique_violation(
            exc=err,
            constraint_name="uq_rotations_server_id_channel_id",
        ):
            owner_alias = await self._find_channel_owner_alias(
                server_id=server_id,
                channel_id=channel_id,
                exclude_rotation_id=exclude_rotation_id,
            )
            raise RotationChannelAlreadyBoundError(
                server_id=server_id,
                channel_id=channel_id,
                owner_alias=owner_alias,
            ) from err
        if role_id is not None and is_unique_violation(exc=err, constraint_name="uq_rotations_server_role_id"):
            raise RotationRoleAlreadyAssignedError(server_id=server_id, role_id=role_id) from err
        raise err

    async def _fetch_by_id_and_server(self, *, server_id: int, rotation_id: UUID) -> Rotation | None:
        statement = (
            select(Rotation)
            .where(Rotation.id == rotation_id, Rotation.server_id == server_id)
            .execution_options(populate_existing=True)
        )
        return await self._session.scalar(statement)

    async def get(self, payload: GetRotationInput) -> RotationRecord | None:
        """Loads a rotation matching `payload`'s selector, or `None` if absent."""
        statement = select(Rotation).where(*_rotation_lookup_filters(payload)).execution_options(populate_existing=True)
        row = await self._session.scalar(statement)
        return to_rotation_record(row) if row is not None else None

    async def lock_for_update(self, *, server_id: int, rotation_id: UUID) -> RotationRecord | None:
        """Acquires a row-level `FOR UPDATE` lock on the rotation inside the active transaction."""
        statement = (
            select(Rotation)
            .where(Rotation.id == rotation_id, Rotation.server_id == server_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        row = await self._session.scalar(statement)
        return to_rotation_record(row) if row is not None else None

    async def get_summary(
        self,
        *,
        server_id: int,
        rotation_id: UUID,
        member_user_id: int | None = None,
        as_of_utc: datetime | None = None,
    ) -> RotationSummary | None:
        """Loads a rotation summary with leaders, roster count, teams, slots, and optional active holders."""
        is_member_expr: ColumnElement[bool] = (
            exists().where(
                RotationMember.rotation_id == Rotation.id,
                RotationMember.user_id == member_user_id,
            )
            if member_user_id is not None
            else literal(False)
        )
        # Phase 1: Fetch the rotation row with correlated leader IDs, member count, and membership flag.
        header_stmt = (
            select(
                Rotation,
                _member_count_subquery().label("member_count"),
                _leader_ids_subquery().label("leader_ids"),
                is_member_expr.label("is_member"),
            )
            .where(
                Rotation.id == rotation_id,
                Rotation.server_id == server_id,
            )
            .execution_options(populate_existing=True)
        )
        header_row = (await self._session.execute(header_stmt)).one_or_none()
        if header_row is None:
            return None

        rotation: Rotation = header_row[0]
        include_active = rotation.status is RotationStatus.RUNNING and as_of_utc is not None

        # Phase 2: Load ordered teams for this rotation.
        teams_stmt = (
            select(RotationTeam.id, RotationTeam.name, RotationTeam.sort_order)
            .where(RotationTeam.rotation_id == rotation.id)
            .order_by(RotationTeam.sort_order.asc(), RotationTeam.id.asc())
        )
        team_rows = (await self._session.execute(teams_stmt)).all()

        # Phase 3: Load slot summaries only when at least one team exists.
        slots_by_team: dict[UUID, list[RotationSlotSummary]] = {}
        if team_rows:
            columns: list[Any] = [
                RotationSlot.id,
                RotationSlot.team_id,
                RotationSlot.name,
                RotationSlot.sort_order,
                RotationSlot.seeded_user_id,
                RotationSlot.seeded_block_count,
                _slot_priority_count_subquery().label("priority_count"),
            ]
            slots_stmt: Any = select(*columns).join(RotationTeam, RotationTeam.id == RotationSlot.team_id)
            if include_active and as_of_utc is not None:
                active_block_start = floor_30m(ts=ensure_utc_datetime(as_of_utc))
                slots_stmt = slots_stmt.add_columns(
                    RotationBlock.user_id.label("active_user_id"),
                    RotationBlock.state.label("active_state"),
                ).outerjoin(
                    RotationBlock,
                    (RotationBlock.slot_id == RotationSlot.id)
                    & (RotationBlock.block_start_utc == active_block_start)
                    & (RotationBlock.state != RotationBlockState.UNCONFIRMED),
                )
            else:
                slots_stmt = slots_stmt.add_columns(
                    literal_column("NULL").label("active_user_id"),
                    literal_column("NULL").label("active_state"),
                )

            slots_stmt = slots_stmt.where(RotationSlot.rotation_id == rotation.id).order_by(
                RotationTeam.sort_order.asc(),
                RotationTeam.id.asc(),
                RotationSlot.sort_order.asc(),
                RotationSlot.id.asc(),
            )
            slot_rows = (await self._session.execute(slots_stmt)).all()
            for slot_row in slot_rows:
                active_user_id = int(slot_row.active_user_id) if slot_row.active_user_id is not None else None
                summary_slot = RotationSlotSummary(
                    slot_id=slot_row.id,
                    team_id=slot_row.team_id,
                    name=slot_row.name,
                    sort_order=int(slot_row.sort_order),
                    seeded_user_id=int(slot_row.seeded_user_id) if slot_row.seeded_user_id is not None else None,
                    seeded_block_count=(
                        int(slot_row.seeded_block_count) if slot_row.seeded_block_count is not None else None
                    ),
                    priority_count=int(slot_row.priority_count or 0),
                    active_user_id=active_user_id,
                    active_state=slot_row.active_state if active_user_id is not None else None,
                )
                slots_by_team.setdefault(summary_slot.team_id, []).append(summary_slot)

        teams = tuple(
            RotationTeamSummary(
                team_id=team_row.id,
                name=team_row.name,
                sort_order=int(team_row.sort_order),
                slot_count=len(team_slots := slots_by_team.get(team_row.id, [])),
                slots=tuple(team_slots),
                seeded_slot_count=sum(1 for slot in team_slots if slot.seeded_user_id is not None),
                active_slot_count=(
                    sum(1 for slot in team_slots if slot.active_user_id is not None) if include_active else 0
                ),
            )
            for team_row in team_rows
        )
        raw_leader_ids = header_row.leader_ids or ()
        return RotationSummary(
            rotation=to_rotation_record(rotation),
            leader_ids=tuple(int(uid) for uid in raw_leader_ids),
            member_count=int(header_row.member_count or 0),
            teams=teams,
            is_member=bool(header_row.is_member),
        )

    async def list_page(self, payload: ListRotationsInput) -> RotationListPage:
        """Returns a paginated, alias-sorted slice of rotations for `payload.server_id`."""
        # Invalid alias prefixes are coerced to None by the validator; return empty without querying.
        if payload.alias_prefix is None:
            return RotationListPage(
                entries=(),
                page=0,
                page_size=payload.page_size,
                total_count=0,
                total_pages=1,
            )

        filters = _rotation_list_filters(payload)
        count_stmt = select(func.count()).select_from(Rotation).where(*filters)
        total_count = int((await self._session.scalar(count_stmt)) or 0)
        bounds = compute_page_bounds(
            total_count=total_count,
            page=payload.page,
            page_size=payload.page_size,
        )
        if bounds.total_count == 0:
            return RotationListPage(
                entries=(),
                page=bounds.page,
                page_size=bounds.page_size,
                total_count=0,
                total_pages=bounds.total_pages,
            )

        list_stmt = (
            select(
                Rotation.id,
                Rotation.server_id,
                Rotation.channel_id,
                Rotation.name,
                Rotation.alias,
                Rotation.access,
                Rotation.status,
                _team_count_subquery().label("team_count"),
                _slot_count_subquery().label("slot_count"),
                _member_count_subquery().label("member_count"),
                _leader_ids_subquery().label("leader_ids"),
            )
            .where(*filters)
            .order_by(Rotation.alias.asc())
            .offset(bounds.offset)
            .limit(bounds.page_size)
        )
        rows = (await self._session.execute(list_stmt)).all()
        entries = tuple(
            RotationListEntry(
                rotation_id=row.id,
                server_id=int(row.server_id),
                channel_id=int(row.channel_id),
                name=row.name,
                alias=row.alias,
                access=row.access,
                status=row.status,
                team_count=int(row.team_count or 0),
                slot_count=int(row.slot_count or 0),
                member_count=int(row.member_count or 0),
                leader_ids=tuple(int(uid) for uid in (row.leader_ids or ())),
            )
            for row in rows
        )
        return RotationListPage(
            entries=entries,
            page=bounds.page,
            page_size=bounds.page_size,
            total_count=bounds.total_count,
            total_pages=bounds.total_pages,
        )

    async def list_running(self, *, server_id: int | None = None) -> tuple[RunningRotationRef, ...]:
        """Lists running rotations ordered by `(started_at, id)`."""
        predicates: list[ColumnElement[bool]] = [
            Rotation.status == RotationStatus.RUNNING,
            Rotation.horizon_end_utc.is_not(None),
            Rotation.started_at.is_not(None),
        ]
        if server_id is not None:
            predicates.append(Rotation.server_id == server_id)
        statement = (
            select(
                Rotation.id,
                Rotation.server_id,
                Rotation.channel_id,
                Rotation.alias,
                Rotation.horizon_end_utc,
                Rotation.sticky_message_id,
                Rotation.started_at,
            )
            .where(*predicates)
            .order_by(Rotation.started_at.asc(), Rotation.id.asc())
        )
        rows = (await self._session.execute(statement)).all()
        return tuple(
            RunningRotationRef(
                rotation_id=row.id,
                server_id=int(row.server_id),
                channel_id=int(row.channel_id),
                alias=row.alias,
                horizon_end_utc=ensure_utc_datetime(row.horizon_end_utc),
                sticky_message_id=int(row.sticky_message_id) if row.sticky_message_id is not None else None,
                started_at=ensure_utc_datetime(row.started_at),
            )
            for row in rows
        )

    async def list_channel_bindings(
        self,
        *,
        server_id: int | None = None,
    ) -> tuple[CachedRotationChannelBinding, ...]:
        """Returns running and stopped channel bindings for startup warmup or server cache reloads."""
        statement = select(
            Rotation.server_id,
            Rotation.channel_id,
            Rotation.id,
            Rotation.alias,
            Rotation.status,
        )
        if server_id is not None:
            statement = statement.where(Rotation.server_id == server_id).order_by(Rotation.channel_id.asc())
        else:
            statement = statement.order_by(Rotation.server_id.asc(), Rotation.channel_id.asc())
        rows = (await self._session.execute(statement)).all()
        return tuple(
            CachedRotationChannelBinding(
                server_id=int(row.server_id),
                channel_id=int(row.channel_id),
                rotation_id=row.id,
                alias=row.alias,
                status=row.status,
            )
            for row in rows
        )

    async def create(self, payload: CreateRotationInput) -> RotationRecord:
        """Inserts a stopped rotation row inside a savepoint so conflicts stay recoverable."""
        rotation = Rotation(
            id=uuid4(),
            server_id=payload.server_id,
            channel_id=payload.channel_id,
            name=payload.name,
            alias=payload.alias,
            access=payload.access,
            description=payload.description,
            role_id=payload.role_id,
            status=RotationStatus.STOPPED,
            horizon_end_utc=None,
            sticky_message_id=None,
            started_at=None,
            created_by=payload.created_by,
            created_at=payload.curr_time,
            updated_at=payload.curr_time,
        )
        try:
            # Savepoint prevents a unique violation from poisoning the surrounding transaction
            # when we query the conflicting channel's owner alias.
            async with self._session.begin_nested():
                self._session.add(rotation)
                await self._session.flush()
        except IntegrityError as err:
            await self._translate_write_integrity_error(
                err=err,
                server_id=payload.server_id,
                alias=payload.alias,
                channel_id=payload.channel_id,
                role_id=payload.role_id,
            )
        return to_rotation_record(rotation)

    async def update(self, payload: UpdateRotationInput) -> RotationRecord:
        """Applies partial metadata or channel-binding updates to a rotation row."""
        if not payload.has_changes:
            existing = await self._fetch_by_id_and_server(
                server_id=payload.server_id,
                rotation_id=payload.rotation_id,
            )
            if existing is None:
                raise RotationNotFoundError(rotation_id=payload.rotation_id)
            return to_rotation_record(existing)

        values: dict[str, object] = {"updated_at": payload.curr_time}
        for column_name, field_value in (
            ("name", payload.name),
            ("alias", payload.alias),
            ("access", payload.access),
            ("description", payload.description),
            ("role_id", payload.role_id),
            ("channel_id", payload.channel_id),
        ):
            if not isinstance(field_value, UnsetType):
                values[column_name] = field_value

        statement = (
            update(Rotation)
            .where(Rotation.id == payload.rotation_id, Rotation.server_id == payload.server_id)
            .values(**values)
            .returning(Rotation)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        try:
            async with self._session.begin_nested():
                updated = await self._session.scalar(statement)
        except IntegrityError as err:
            await self._translate_write_integrity_error(
                err=err,
                server_id=payload.server_id,
                alias=None if isinstance(payload.alias, UnsetType) else payload.alias,
                channel_id=None if isinstance(payload.channel_id, UnsetType) else payload.channel_id,
                role_id=None if isinstance(payload.role_id, UnsetType) else payload.role_id,
                exclude_rotation_id=payload.rotation_id,
            )
        if updated is None:
            raise RotationNotFoundError(rotation_id=payload.rotation_id)
        return to_rotation_record(updated)

    async def delete(self, *, server_id: int, rotation_id: UUID) -> RotationRecord:
        """Deletes a rotation row and returns its snapshot, raising if absent."""
        statement = (
            delete(Rotation)
            .where(Rotation.id == rotation_id, Rotation.server_id == server_id)
            .returning(Rotation)
            .execution_options(synchronize_session=False)
        )
        deleted = await self._session.scalar(statement)
        if deleted is None:
            raise RotationNotFoundError(rotation_id=rotation_id)
        return to_rotation_record(deleted)

    async def set_status(self, payload: SetRotationStatusInput) -> RotationRecord:
        """Persists `status`, `horizon_end_utc`, and `started_at` verbatim."""
        statement = (
            update(Rotation)
            .where(Rotation.id == payload.rotation_id, Rotation.server_id == payload.server_id)
            .values(
                status=payload.status,
                horizon_end_utc=ensure_optional_utc(payload.horizon_end_utc),
                started_at=ensure_optional_utc(payload.started_at),
                updated_at=payload.curr_time,
            )
            .returning(Rotation)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        updated = await self._session.scalar(statement)
        if updated is None:
            raise RotationNotFoundError(rotation_id=payload.rotation_id)
        return to_rotation_record(updated)

    async def set_horizon_end_utc(self, payload: SetRotationHorizonInput) -> RotationRecord:
        """Updates a running rotation's populated block horizon timestamp."""
        statement = (
            update(Rotation)
            .where(Rotation.id == payload.rotation_id, Rotation.server_id == payload.server_id)
            .values(
                horizon_end_utc=payload.horizon_end_utc,
                updated_at=payload.curr_time,
            )
            .returning(Rotation)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        updated = await self._session.scalar(statement)
        if updated is None:
            raise RotationNotFoundError(rotation_id=payload.rotation_id)
        return to_rotation_record(updated)

    async def set_sticky_message_id(
        self,
        *,
        server_id: int,
        rotation_id: UUID,
        sticky_message_id: int | None,
        curr_time: datetime,
    ) -> RotationRecord:
        """Sets or clears `sticky_message_id` for a rotation."""
        if sticky_message_id is not None:
            validate_positive_snowflake(value=sticky_message_id, field_name="sticky_message_id")
        normalized_now = ensure_utc_datetime(curr_time)
        statement = (
            update(Rotation)
            .where(Rotation.id == rotation_id, Rotation.server_id == server_id)
            .values(
                sticky_message_id=sticky_message_id,
                updated_at=normalized_now,
            )
            .returning(Rotation)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        updated = await self._session.scalar(statement)
        if updated is None:
            raise RotationNotFoundError(rotation_id=rotation_id)
        return to_rotation_record(updated)
