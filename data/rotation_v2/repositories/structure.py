"""SQLAlchemy implementation of `RotationStructureRepository`."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, delete, exists, func, literal, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from data.common.errors import is_foreign_key_violation, is_unique_violation
from data.common.validators import ensure_utc_datetime
from data.rotation_v2.errors import (
    RotationNotFoundError,
    RotationPriorityNonMemberError,
    RotationSlotNameAlreadyExistsError,
    RotationSlotNotFoundError,
    RotationSlotSeedConflictError,
    RotationTeamNameAlreadyExistsError,
    RotationTeamNotFoundError,
)
from data.rotation_v2.models import (
    Rotation,
    RotationMember,
    RotationSlot,
    RotationSlotPriority,
    RotationTeam,
)
from data.rotation_v2.repositories.common import (
    escape_like_pattern,
    require_rotation_in_server,
    rotation_exists_in_server,
    to_slot_record,
    to_team_record,
)
from data.rotation_v2.types import (
    RotationSlotAutocompleteEntry,
    RotationSlotRecord,
    RotationTeamAutocompleteEntry,
    RotationTeamRecord,
)
from data.rotation_v2.validators import (
    CreateSlotInput,
    CreateTeamInput,
    RenameSlotInput,
    RenameTeamInput,
    SearchSlotsInput,
    SearchTeamsInput,
    SetSlotPrioritiesInput,
    SetSlotSeedInput,
)


class SqlAlchemyRotationStructureRepository:
    """Thin SQLAlchemy persistence repository for teams, slots, priorities, and seeds."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _load_slot_with_priorities(
        self,
        *,
        server_id: int,
        rotation_id: UUID,
        slot_id: UUID,
    ) -> RotationSlot | None:
        statement = (
            select(RotationSlot)
            .join(Rotation, Rotation.id == RotationSlot.rotation_id)
            .where(
                Rotation.server_id == server_id,
                RotationSlot.rotation_id == rotation_id,
                RotationSlot.id == slot_id,
            )
            .options(selectinload(RotationSlot.priorities))
            .execution_options(populate_existing=True)
        )
        return await self._session.scalar(statement)

    async def _require_slot_with_priorities(
        self,
        *,
        server_id: int,
        rotation_id: UUID,
        slot_id: UUID,
    ) -> RotationSlot:
        slot = await self._load_slot_with_priorities(
            server_id=server_id,
            rotation_id=rotation_id,
            slot_id=slot_id,
        )
        if slot is None:
            if not await rotation_exists_in_server(
                session=self._session,
                server_id=server_id,
                rotation_id=rotation_id,
            ):
                raise RotationNotFoundError(rotation_id=rotation_id)
            raise RotationSlotNotFoundError(slot_id=slot_id, rotation_id=rotation_id)
        return slot

    async def _require_slot_exists(
        self,
        *,
        server_id: int,
        rotation_id: UUID,
        slot_id: UUID,
    ) -> None:
        statement = (
            select(literal(1))
            .select_from(RotationSlot)
            .join(Rotation, Rotation.id == RotationSlot.rotation_id)
            .where(
                Rotation.server_id == server_id,
                RotationSlot.rotation_id == rotation_id,
                RotationSlot.id == slot_id,
            )
        )
        if (await self._session.scalar(statement)) is None:
            if not await rotation_exists_in_server(
                session=self._session,
                server_id=server_id,
                rotation_id=rotation_id,
            ):
                raise RotationNotFoundError(rotation_id=rotation_id)
            raise RotationSlotNotFoundError(slot_id=slot_id, rotation_id=rotation_id)

    async def _find_missing_roster_members(
        self,
        *,
        rotation_id: UUID,
        user_ids: tuple[int, ...],
    ) -> tuple[int, ...]:
        if not user_ids:
            return ()
        statement = select(RotationMember.user_id).where(
            RotationMember.rotation_id == rotation_id,
            RotationMember.user_id.in_(user_ids),
        )
        present_ids = {int(uid) for uid in (await self._session.scalars(statement)).all()}
        return tuple(uid for uid in user_ids if uid not in present_ids)

    async def _find_seed_conflict(
        self,
        *,
        rotation_id: UUID,
        user_id: int,
        exclude_slot_id: UUID,
    ) -> tuple[UUID, str | None, str | None]:
        statement = (
            select(
                RotationSlot.id,
                RotationSlot.name.label("slot_name"),
                RotationTeam.name.label("team_name"),
            )
            .join(RotationTeam, RotationTeam.id == RotationSlot.team_id)
            .where(
                RotationSlot.rotation_id == rotation_id,
                RotationSlot.seeded_user_id == user_id,
                RotationSlot.id != exclude_slot_id,
            )
        )
        row = (await self._session.execute(statement)).one_or_none()
        if row is None:
            return exclude_slot_id, None, None
        return row.id, row.slot_name, row.team_name

    async def count_teams(self, *, rotation_id: UUID) -> int:
        """Counts teams configured in `rotation_id`."""
        statement = select(func.count()).select_from(RotationTeam).where(RotationTeam.rotation_id == rotation_id)
        return int((await self._session.scalar(statement)) or 0)

    async def count_slots(self, *, rotation_id: UUID, team_id: UUID | None = None) -> int:
        """Counts slots in `rotation_id`, optionally restricted to one `team_id`."""
        predicates: list[ColumnElement[bool]] = [RotationSlot.rotation_id == rotation_id]
        if team_id is not None:
            predicates.append(RotationSlot.team_id == team_id)
        statement = select(func.count()).select_from(RotationSlot).where(*predicates)
        return int((await self._session.scalar(statement)) or 0)

    async def list_teams(self, *, server_id: int, rotation_id: UUID) -> tuple[RotationTeamRecord, ...]:
        """Lists teams for `(server_id, rotation_id)` ordered by creation order."""
        statement = (
            select(RotationTeam)
            .join(Rotation, Rotation.id == RotationTeam.rotation_id)
            .where(Rotation.server_id == server_id, RotationTeam.rotation_id == rotation_id)
            .order_by(RotationTeam.sort_order.asc(), RotationTeam.id.asc())
            .execution_options(populate_existing=True)
        )
        rows = (await self._session.scalars(statement)).all()
        return tuple(to_team_record(row) for row in rows)

    async def list_slots(
        self,
        *,
        server_id: int,
        rotation_id: UUID,
        team_id: UUID | None = None,
    ) -> tuple[RotationSlotRecord, ...]:
        """Lists slots with eager-loaded priorities ordered by team and slot creation order."""
        predicates: list[ColumnElement[bool]] = [
            Rotation.server_id == server_id,
            RotationSlot.rotation_id == rotation_id,
        ]
        if team_id is not None:
            predicates.append(RotationSlot.team_id == team_id)
        statement = (
            select(RotationSlot)
            .join(RotationTeam, RotationTeam.id == RotationSlot.team_id)
            .join(Rotation, Rotation.id == RotationSlot.rotation_id)
            .where(*predicates)
            .options(selectinload(RotationSlot.priorities))
            .order_by(
                RotationTeam.sort_order.asc(),
                RotationTeam.id.asc(),
                RotationSlot.sort_order.asc(),
                RotationSlot.id.asc(),
            )
            .execution_options(populate_existing=True)
        )
        rows = (await self._session.scalars(statement)).all()
        return tuple(to_slot_record(row) for row in rows)

    async def get_slot(self, *, server_id: int, rotation_id: UUID, slot_id: UUID) -> RotationSlotRecord | None:
        """Loads a single slot with priorities, or `None` if absent."""
        slot = await self._load_slot_with_priorities(
            server_id=server_id,
            rotation_id=rotation_id,
            slot_id=slot_id,
        )
        return to_slot_record(slot) if slot is not None else None

    async def search_teams(self, payload: SearchTeamsInput) -> tuple[RotationTeamAutocompleteEntry, ...]:
        """Searches teams bound to `(payload.server_id, payload.channel_id)` for autocomplete."""
        statement = (
            select(
                RotationTeam.id.label("team_id"),
                RotationTeam.name.label("name"),
                RotationTeam.sort_order.label("sort_order"),
            )
            .join(Rotation, Rotation.id == RotationTeam.rotation_id)
            .where(
                Rotation.server_id == payload.server_id,
                Rotation.channel_id == payload.channel_id,
            )
        )
        cleaned_query = payload.query.strip()
        if cleaned_query:
            escaped = escape_like_pattern(value=cleaned_query)
            statement = statement.where(RotationTeam.name.ilike(f"%{escaped}%", escape="\\"))
        statement = statement.order_by(RotationTeam.sort_order.asc(), RotationTeam.id.asc()).limit(payload.limit)
        rows = (await self._session.execute(statement)).all()
        return tuple(
            RotationTeamAutocompleteEntry(
                team_id=row.team_id,
                name=row.name,
                sort_order=int(row.sort_order),
            )
            for row in rows
        )

    async def search_slots(self, payload: SearchSlotsInput) -> tuple[RotationSlotAutocompleteEntry, ...]:
        """Searches slots bound to `(payload.server_id, payload.channel_id)` for autocomplete."""
        predicates: list[ColumnElement[bool]] = [
            Rotation.server_id == payload.server_id,
            Rotation.channel_id == payload.channel_id,
        ]
        if payload.team_id is not None:
            predicates.append(RotationSlot.team_id == payload.team_id)

        cleaned_query = payload.query.strip()
        if cleaned_query:
            escaped = escape_like_pattern(value=cleaned_query)
            pattern = f"%{escaped}%"
            predicates.append(
                RotationSlot.name.ilike(pattern, escape="\\")
                | RotationTeam.name.ilike(pattern, escape="\\")
                | (literal("[") + RotationTeam.name + "] " + RotationSlot.name).ilike(pattern, escape="\\")
                | (RotationTeam.name + " " + RotationSlot.name).ilike(pattern, escape="\\")
                | (RotationTeam.name + ": " + RotationSlot.name).ilike(pattern, escape="\\")
                | (RotationTeam.name + ":" + RotationSlot.name).ilike(pattern, escape="\\")
            )

        statement = (
            select(
                RotationSlot.id.label("slot_id"),
                RotationSlot.team_id.label("team_id"),
                RotationTeam.name.label("team_name"),
                RotationSlot.name.label("slot_name"),
                RotationTeam.sort_order.label("team_sort_order"),
                RotationSlot.sort_order.label("slot_sort_order"),
            )
            .join(RotationTeam, RotationTeam.id == RotationSlot.team_id)
            .join(Rotation, Rotation.id == RotationSlot.rotation_id)
            .where(*predicates)
            .order_by(
                RotationTeam.sort_order.asc(),
                RotationTeam.id.asc(),
                RotationSlot.sort_order.asc(),
                RotationSlot.id.asc(),
            )
            .limit(payload.limit)
        )
        rows = (await self._session.execute(statement)).all()
        return tuple(
            RotationSlotAutocompleteEntry(
                slot_id=row.slot_id,
                team_id=row.team_id,
                team_name=row.team_name,
                slot_name=row.slot_name,
                team_sort_order=int(row.team_sort_order),
                slot_sort_order=int(row.slot_sort_order),
            )
            for row in rows
        )

    async def create_team(self, payload: CreateTeamInput) -> RotationTeamRecord:
        """Inserts a new team inside a savepoint and translates duplicate-name conflicts."""
        await require_rotation_in_server(
            session=self._session,
            server_id=payload.server_id,
            rotation_id=payload.rotation_id,
        )
        team = RotationTeam(
            id=uuid4(),
            rotation_id=payload.rotation_id,
            name=payload.name,
            created_at=payload.curr_time,
            updated_at=payload.curr_time,
        )
        try:
            async with self._session.begin_nested():
                self._session.add(team)
                await self._session.flush()
        except IntegrityError as err:
            if is_unique_violation(exc=err, constraint_name="uq_rotation_teams_rotation_name"):
                raise RotationTeamNameAlreadyExistsError(
                    rotation_id=payload.rotation_id,
                    name=payload.name,
                ) from err
            if is_foreign_key_violation(exc=err):
                raise RotationNotFoundError(rotation_id=payload.rotation_id) from err
            raise
        return to_team_record(team)

    async def rename_team(self, payload: RenameTeamInput) -> RotationTeamRecord:
        """Renames an existing team and translates case-insensitive name collisions."""
        statement = (
            update(RotationTeam)
            .where(
                RotationTeam.id == payload.team_id,
                RotationTeam.rotation_id == payload.rotation_id,
                exists().where(
                    Rotation.id == payload.rotation_id,
                    Rotation.server_id == payload.server_id,
                ),
            )
            .values(name=payload.name, updated_at=payload.curr_time)
            .returning(RotationTeam)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        try:
            async with self._session.begin_nested():
                updated = await self._session.scalar(statement)
        except IntegrityError as err:
            if is_unique_violation(exc=err, constraint_name="uq_rotation_teams_rotation_name"):
                raise RotationTeamNameAlreadyExistsError(
                    rotation_id=payload.rotation_id,
                    name=payload.name,
                ) from err
            raise
        if updated is None:
            if not await rotation_exists_in_server(
                session=self._session,
                server_id=payload.server_id,
                rotation_id=payload.rotation_id,
            ):
                raise RotationNotFoundError(rotation_id=payload.rotation_id)
            raise RotationTeamNotFoundError(team_id=payload.team_id, rotation_id=payload.rotation_id)
        return to_team_record(updated)

    async def delete_team(self, *, server_id: int, rotation_id: UUID, team_id: UUID) -> int:
        """Deletes a team and its slots, returning the number of deleted slots."""
        rotation_exists_clause = exists().where(
            Rotation.id == rotation_id,
            Rotation.server_id == server_id,
        )
        # Delete slots explicitly first so we return the exact count removed with the team.
        delete_slots_stmt = (
            delete(RotationSlot)
            .where(
                RotationSlot.team_id == team_id,
                RotationSlot.rotation_id == rotation_id,
                rotation_exists_clause,
            )
            .execution_options(synchronize_session=False)
        )
        slot_result = await self._session.execute(delete_slots_stmt)
        removed_slot_count = int(getattr(slot_result, "rowcount", 0) or 0)

        delete_team_stmt = (
            delete(RotationTeam)
            .where(
                RotationTeam.id == team_id,
                RotationTeam.rotation_id == rotation_id,
                rotation_exists_clause,
            )
            .execution_options(synchronize_session=False)
        )
        team_result = await self._session.execute(delete_team_stmt)
        if int(getattr(team_result, "rowcount", 0) or 0) == 0:
            if not await rotation_exists_in_server(
                session=self._session,
                server_id=server_id,
                rotation_id=rotation_id,
            ):
                raise RotationNotFoundError(rotation_id=rotation_id)
            raise RotationTeamNotFoundError(team_id=team_id, rotation_id=rotation_id)
        return removed_slot_count

    async def create_slot(self, payload: CreateSlotInput) -> RotationSlotRecord:
        """Inserts a new slot into a verified team and returns its DTO with empty priorities."""
        team_check = (
            select(literal(1))
            .select_from(RotationTeam)
            .join(Rotation, Rotation.id == RotationTeam.rotation_id)
            .where(
                Rotation.server_id == payload.server_id,
                RotationTeam.rotation_id == payload.rotation_id,
                RotationTeam.id == payload.team_id,
            )
        )
        if (await self._session.scalar(team_check)) is None:
            if not await rotation_exists_in_server(
                session=self._session,
                server_id=payload.server_id,
                rotation_id=payload.rotation_id,
            ):
                raise RotationNotFoundError(rotation_id=payload.rotation_id)
            raise RotationTeamNotFoundError(team_id=payload.team_id, rotation_id=payload.rotation_id)

        slot = RotationSlot(
            id=uuid4(),
            rotation_id=payload.rotation_id,
            team_id=payload.team_id,
            name=payload.name,
            seeded_user_id=None,
            seeded_block_count=None,
            created_at=payload.curr_time,
            updated_at=payload.curr_time,
        )
        try:
            async with self._session.begin_nested():
                self._session.add(slot)
                await self._session.flush()
        except IntegrityError as err:
            if is_unique_violation(exc=err, constraint_name="uq_rotation_slots_team_name"):
                raise RotationSlotNameAlreadyExistsError(
                    team_id=payload.team_id,
                    name=payload.name,
                ) from err
            if is_foreign_key_violation(exc=err, constraint_name="fk_rotation_slots_rotation_team"):
                # Re-check rotation existence first so a concurrent rotation delete raises RotationNotFoundError.
                await require_rotation_in_server(
                    session=self._session,
                    server_id=payload.server_id,
                    rotation_id=payload.rotation_id,
                )
                raise RotationTeamNotFoundError(
                    team_id=payload.team_id,
                    rotation_id=payload.rotation_id,
                ) from err
            raise
        # Pass empty priorities explicitly so we do not trigger lazy="raise" on a newly inserted slot.
        return to_slot_record(slot, priority_user_ids=())

    async def rename_slot(self, payload: RenameSlotInput) -> RotationSlotRecord:
        """Renames an existing slot and translates case-insensitive team-local name collisions."""
        slot = await self._require_slot_with_priorities(
            server_id=payload.server_id,
            rotation_id=payload.rotation_id,
            slot_id=payload.slot_id,
        )
        team_id = slot.team_id
        priority_user_ids = tuple(int(priority.user_id) for priority in slot.priorities)
        statement = (
            update(RotationSlot)
            .where(
                RotationSlot.id == payload.slot_id,
                RotationSlot.rotation_id == payload.rotation_id,
            )
            .values(name=payload.name, updated_at=payload.curr_time)
            .returning(RotationSlot)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        try:
            async with self._session.begin_nested():
                updated = await self._session.scalar(statement)
        except IntegrityError as err:
            if is_unique_violation(exc=err, constraint_name="uq_rotation_slots_team_name"):
                raise RotationSlotNameAlreadyExistsError(
                    team_id=team_id,
                    name=payload.name,
                ) from err
            raise
        if updated is None:
            raise RotationSlotNotFoundError(slot_id=payload.slot_id, rotation_id=payload.rotation_id)
        return to_slot_record(updated, priority_user_ids=priority_user_ids)

    async def delete_slot(self, *, server_id: int, rotation_id: UUID, slot_id: UUID) -> RotationSlotRecord:
        """Deletes a slot and returns its pre-delete snapshot."""
        slot = await self._require_slot_with_priorities(
            server_id=server_id,
            rotation_id=rotation_id,
            slot_id=slot_id,
        )
        snapshot = to_slot_record(slot)
        statement = (
            delete(RotationSlot)
            .where(
                RotationSlot.id == slot_id,
                RotationSlot.rotation_id == rotation_id,
            )
            .execution_options(synchronize_session=False)
        )
        result = await self._session.execute(statement)
        if int(getattr(result, "rowcount", 0) or 0) == 0:
            raise RotationSlotNotFoundError(slot_id=slot_id, rotation_id=rotation_id)
        if slot in self._session:
            self._session.expunge(slot)
        return snapshot

    async def set_slot_priorities(self, payload: SetSlotPrioritiesInput) -> tuple[int, ...]:
        """Replaces a slot's priority pool after verifying all users belong to the rotation roster."""
        await self._require_slot_exists(
            server_id=payload.server_id,
            rotation_id=payload.rotation_id,
            slot_id=payload.slot_id,
        )
        missing_members = await self._find_missing_roster_members(
            rotation_id=payload.rotation_id,
            user_ids=payload.user_ids,
        )
        if missing_members:
            raise RotationPriorityNonMemberError(non_member_user_ids=missing_members)

        try:
            async with self._session.begin_nested():
                await self._session.execute(
                    delete(RotationSlotPriority)
                    .where(
                        RotationSlotPriority.slot_id == payload.slot_id,
                        RotationSlotPriority.rotation_id == payload.rotation_id,
                    )
                    .execution_options(synchronize_session=False)
                )
                if payload.user_ids:
                    rows = [
                        {
                            "slot_id": payload.slot_id,
                            "user_id": uid,
                            "rotation_id": payload.rotation_id,
                            "added_at": payload.curr_time,
                        }
                        for uid in payload.user_ids
                    ]
                    await self._session.execute(pg_insert(RotationSlotPriority).values(rows))
                update_result = await self._session.execute(
                    update(RotationSlot)
                    .where(
                        RotationSlot.id == payload.slot_id,
                        RotationSlot.rotation_id == payload.rotation_id,
                    )
                    .values(updated_at=payload.curr_time)
                    .execution_options(synchronize_session=False)
                )
        except IntegrityError as err:
            if is_foreign_key_violation(exc=err, constraint_name="fk_rotation_slot_priorities_rotation_slot"):
                await require_rotation_in_server(
                    session=self._session,
                    server_id=payload.server_id,
                    rotation_id=payload.rotation_id,
                )
                raise RotationSlotNotFoundError(
                    slot_id=payload.slot_id,
                    rotation_id=payload.rotation_id,
                ) from err
            if is_foreign_key_violation(exc=err, constraint_name="fk_rotation_slot_priorities_rotation_member"):
                # Concurrent roster removal raced between our pre-check and insert; report missing IDs.
                raced_missing = await self._find_missing_roster_members(
                    rotation_id=payload.rotation_id,
                    user_ids=payload.user_ids,
                )
                raise RotationPriorityNonMemberError(
                    non_member_user_ids=raced_missing or payload.user_ids,
                ) from err
            raise
        # Guard against concurrent slot deletion when user_ids=() skipped the FK-checked insert.
        if int(getattr(update_result, "rowcount", 0) or 0) == 0:
            await require_rotation_in_server(
                session=self._session,
                server_id=payload.server_id,
                rotation_id=payload.rotation_id,
            )
            raise RotationSlotNotFoundError(
                slot_id=payload.slot_id,
                rotation_id=payload.rotation_id,
            )
        # Match the `(added_at, user_id)` ordering used when reading priorities back.
        return tuple(sorted(payload.user_ids))

    async def set_slot_seed(self, payload: SetSlotSeedInput) -> RotationSlotRecord:
        """Sets a pre-start seed on a slot and translates duplicate seeded-user conflicts."""
        slot = await self._require_slot_with_priorities(
            server_id=payload.server_id,
            rotation_id=payload.rotation_id,
            slot_id=payload.slot_id,
        )
        priority_user_ids = tuple(int(priority.user_id) for priority in slot.priorities)
        statement = (
            update(RotationSlot)
            .where(
                RotationSlot.id == payload.slot_id,
                RotationSlot.rotation_id == payload.rotation_id,
            )
            .values(
                seeded_user_id=payload.user_id,
                seeded_block_count=payload.block_count,
                updated_at=payload.curr_time,
            )
            .returning(RotationSlot)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        try:
            async with self._session.begin_nested():
                updated = await self._session.scalar(statement)
        except IntegrityError as err:
            if is_unique_violation(exc=err, constraint_name="uq_rotation_slots_rotation_seeded_user"):
                conflict_slot_id, conflict_slot_name, conflict_team_name = await self._find_seed_conflict(
                    rotation_id=payload.rotation_id,
                    user_id=payload.user_id,
                    exclude_slot_id=payload.slot_id,
                )
                raise RotationSlotSeedConflictError(
                    user_id=payload.user_id,
                    existing_slot_id=conflict_slot_id,
                    existing_slot_name=conflict_slot_name,
                    existing_team_name=conflict_team_name,
                ) from err
            raise
        if updated is None:
            raise RotationSlotNotFoundError(slot_id=payload.slot_id, rotation_id=payload.rotation_id)
        return to_slot_record(updated, priority_user_ids=priority_user_ids)

    async def clear_slot_seed(
        self,
        *,
        server_id: int,
        rotation_id: UUID,
        slot_id: UUID,
        curr_time: datetime,
    ) -> bool:
        """Clears the pre-start seed on one slot if present, returning True when cleared."""
        normalized_now = ensure_utc_datetime(curr_time)
        statement = (
            update(RotationSlot)
            .where(
                RotationSlot.id == slot_id,
                RotationSlot.rotation_id == rotation_id,
                RotationSlot.seeded_user_id.is_not(None),
                exists().where(
                    Rotation.id == rotation_id,
                    Rotation.server_id == server_id,
                ),
            )
            .values(
                seeded_user_id=None,
                seeded_block_count=None,
                updated_at=normalized_now,
            )
            .execution_options(synchronize_session=False)
        )
        result = await self._session.execute(statement)
        return int(getattr(result, "rowcount", 0) or 0) > 0

    async def clear_all_seeds(
        self,
        *,
        server_id: int,
        rotation_id: UUID,
        curr_time: datetime,
    ) -> tuple[UUID, ...]:
        """Clears all pre-start seeds in `rotation_id` and returns the affected slot IDs."""
        normalized_now = ensure_utc_datetime(curr_time)
        statement = (
            update(RotationSlot)
            .where(
                RotationSlot.rotation_id == rotation_id,
                RotationSlot.seeded_user_id.is_not(None),
                exists().where(
                    Rotation.id == rotation_id,
                    Rotation.server_id == server_id,
                ),
            )
            .values(
                seeded_user_id=None,
                seeded_block_count=None,
                updated_at=normalized_now,
            )
            .returning(RotationSlot.id)
            .execution_options(synchronize_session=False)
        )
        cleared_ids = (await self._session.scalars(statement)).all()
        return tuple(sorted(cleared_ids))

    async def clear_user_seeds(
        self,
        *,
        server_id: int,
        rotation_id: UUID,
        user_id: int,
        curr_time: datetime,
    ) -> tuple[UUID, ...]:
        """Clears any pre-start seeds referencing `user_id` and returns the affected slot IDs."""
        normalized_now = ensure_utc_datetime(curr_time)
        statement = (
            update(RotationSlot)
            .where(
                RotationSlot.rotation_id == rotation_id,
                RotationSlot.seeded_user_id == user_id,
                exists().where(
                    Rotation.id == rotation_id,
                    Rotation.server_id == server_id,
                ),
            )
            .values(
                seeded_user_id=None,
                seeded_block_count=None,
                updated_at=normalized_now,
            )
            .returning(RotationSlot.id)
            .execution_options(synchronize_session=False)
        )
        cleared_ids = (await self._session.scalars(statement)).all()
        return tuple(sorted(cleared_ids))
