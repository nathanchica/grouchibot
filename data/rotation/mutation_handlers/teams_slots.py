from collections.abc import Iterable
from datetime import datetime
from uuid import uuid4

from sqlalchemy.exc import IntegrityError, NoResultFound

from data.common.errors import (
    DuplicateRecordError,
    RotationLastSlotGuardError,
    RotationPriorityNonMemberError,
    RotationSlotCapacityError,
    RotationSlotPriorityCapacityError,
    RotationTeamCapacityError,
)
from data.common.types import SnowflakeInput, UUIDInput
from data.rotation.constants import (
    MAX_ROTATION_TEAMS,
    MAX_SLOT_PRIORITIES,
    MAX_TEAM_SLOTS,
    RotationStatus,
)
from data.rotation.executors import common as common_executors
from data.rotation.executors import teams_slots as team_slot_executors
from data.rotation.models import RotationSlot, RotationTeam
from data.rotation.mutation_handlers.common import (
    LockedRotationContext,
    find_slot_by_id,
    find_team_by_id,
    reload_rotation_after_write,
    run_locked_rotation_tx,
    translate_slot_unique_error,
    translate_team_unique_error,
)
from data.rotation.types import (
    CreateRotationSlotResult,
    CreateRotationTeamResult,
    DeleteRotationSlotResult,
    DeleteRotationTeamResult,
    RenameRotationSlotResult,
    RenameRotationTeamResult,
    SetRotationSlotPrioritiesResult,
)
from data.rotation.validators import (
    CreateRotationSlotInput,
    CreateRotationTeamInput,
    DeleteRotationSlotInput,
    DeleteRotationTeamInput,
    RenameRotationSlotInput,
    RenameRotationTeamInput,
    SetRotationSlotPrioritiesInput,
)


async def handle_create_rotation_team(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    name: str,
    curr_time: datetime,
) -> CreateRotationTeamResult | None:
    """Validates team name, enforces `MAX_ROTATION_TEAMS`, and adds a new team to a rotation."""
    params = CreateRotationTeamInput(
        rotation_id=rotation_id,
        server_id=server_id,
        name=name,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> CreateRotationTeamResult:
        if len(ctx.rotation.teams) >= MAX_ROTATION_TEAMS:
            raise RotationTeamCapacityError(
                max_teams=MAX_ROTATION_TEAMS,
                current_count=len(ctx.rotation.teams),
            )

        if any(existing.name.lower() == params.name.lower() for existing in ctx.rotation.teams):
            raise DuplicateRecordError(
                f"Rotation team '{params.name}' already exists in rotation '{params.rotation_id}'"
            )

        team_id = uuid4()
        new_team = RotationTeam(
            id=team_id,
            rotation_id=params.rotation_id,
            name=params.name,
            created_at=params.curr_time,
            updated_at=params.curr_time,
        )
        try:
            await team_slot_executors.insert_rotation_team(session=ctx.session, team=new_team)
        except IntegrityError as err:
            translated = translate_team_unique_error(
                err=err,
                rotation_id=params.rotation_id,
                name=params.name,
            )
            if translated is not None:
                raise translated from err
            raise

        await common_executors.touch_rotation_updated_at(
            session=ctx.session,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
            touch_party=True,
        )
        refreshed = await reload_rotation_after_write(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
        )
        created_team = find_team_by_id(rotation=refreshed, team_id=team_id)
        if created_team is None:
            raise NoResultFound(f"Created team missing after write for team_id={team_id}")
        return CreateRotationTeamResult(rotation=refreshed, team=created_team)

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_rename_rotation_team(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    team_id: UUIDInput,
    name: str,
    curr_time: datetime,
) -> RenameRotationTeamResult | None:
    """Validates team name and renames an existing rotation team (allowing case-only renames)."""
    params = RenameRotationTeamInput(
        rotation_id=rotation_id,
        server_id=server_id,
        team_id=team_id,
        name=name,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> RenameRotationTeamResult | None:
        target_team = find_team_by_id(rotation=ctx.rotation, team_id=params.team_id)
        if target_team is None:
            return None

        previous_name = target_team.name
        if previous_name == params.name:
            return RenameRotationTeamResult(
                rotation=ctx.rotation,
                team=target_team,
                previous_name=previous_name,
            )

        # Allow case-only renames of the same team while rejecting collisions with other teams.
        if any(
            existing.id != target_team.id and existing.name.lower() == params.name.lower()
            for existing in ctx.rotation.teams
        ):
            raise DuplicateRecordError(
                f"Rotation team '{params.name}' already exists in rotation '{params.rotation_id}'"
            )

        try:
            updated = await team_slot_executors.update_rotation_team_name(
                session=ctx.session,
                rotation_id=params.rotation_id,
                team_id=params.team_id,
                name=params.name,
                curr_time=params.curr_time,
            )
        except IntegrityError as err:
            translated = translate_team_unique_error(
                err=err,
                rotation_id=params.rotation_id,
                name=params.name,
            )
            if translated is not None:
                raise translated from err
            raise

        if not updated:
            return None

        await common_executors.touch_rotation_updated_at(
            session=ctx.session,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
            touch_party=True,
        )
        refreshed = await reload_rotation_after_write(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
        )
        reloaded_team = find_team_by_id(rotation=refreshed, team_id=params.team_id)
        if reloaded_team is None:
            raise NoResultFound(f"Renamed team missing after write for team_id={params.team_id}")
        return RenameRotationTeamResult(
            rotation=refreshed,
            team=reloaded_team,
            previous_name=previous_name,
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_delete_rotation_team(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    team_id: UUIDInput,
    curr_time: datetime,
) -> DeleteRotationTeamResult | None:
    """Deletes a rotation team while enforcing the running last-slotted-team guard."""
    params = DeleteRotationTeamInput(
        rotation_id=rotation_id,
        server_id=server_id,
        team_id=team_id,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> DeleteRotationTeamResult | None:
        target_team = find_team_by_id(rotation=ctx.rotation, team_id=params.team_id)
        if target_team is None:
            return None

        target_slot_count = len(target_team.slots)
        total_slots = sum(len(team.slots) for team in ctx.rotation.teams)
        # Running rotations must keep at least one configured slot across their teams.
        if ctx.rotation.status is RotationStatus.RUNNING and target_slot_count > 0 and total_slots == target_slot_count:
            raise RotationLastSlotGuardError(target_kind="team")

        # Detach the deleted team snapshot before expire_all() runs during reload.
        ctx.session.expunge(target_team)
        deleted = await team_slot_executors.delete_rotation_team_row(
            session=ctx.session,
            rotation_id=params.rotation_id,
            team_id=params.team_id,
        )
        if not deleted:
            return None

        await common_executors.touch_rotation_updated_at(
            session=ctx.session,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
            touch_party=True,
        )
        refreshed = await reload_rotation_after_write(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
        )
        return DeleteRotationTeamResult(
            rotation=refreshed,
            deleted_team=target_team,
            deleted_slot_count=target_slot_count,
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_create_rotation_slot(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    team_id: UUIDInput,
    name: str,
    curr_time: datetime,
) -> CreateRotationSlotResult | None:
    """Validates slot name, enforces `MAX_TEAM_SLOTS`, and adds a new slot to a team."""
    params = CreateRotationSlotInput(
        rotation_id=rotation_id,
        server_id=server_id,
        team_id=team_id,
        name=name,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> CreateRotationSlotResult | None:
        target_team = find_team_by_id(rotation=ctx.rotation, team_id=params.team_id)
        if target_team is None:
            return None

        if len(target_team.slots) >= MAX_TEAM_SLOTS:
            raise RotationSlotCapacityError(
                max_slots=MAX_TEAM_SLOTS,
                current_count=len(target_team.slots),
                team_name=target_team.name,
            )

        if any(existing.name.lower() == params.name.lower() for existing in target_team.slots):
            raise DuplicateRecordError(f"Rotation slot '{params.name}' already exists in team '{params.team_id}'")

        slot_id = uuid4()
        new_slot = RotationSlot(
            id=slot_id,
            rotation_id=params.rotation_id,
            team_id=params.team_id,
            name=params.name,
            created_at=params.curr_time,
            updated_at=params.curr_time,
        )
        try:
            await team_slot_executors.insert_rotation_slot(session=ctx.session, slot=new_slot)
        except IntegrityError as err:
            translated = translate_slot_unique_error(
                err=err,
                team_id=params.team_id,
                name=params.name,
            )
            if translated is not None:
                raise translated from err
            raise

        await common_executors.touch_rotation_updated_at(
            session=ctx.session,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
            touch_party=True,
        )
        refreshed = await reload_rotation_after_write(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
        )
        found = find_slot_by_id(rotation=refreshed, slot_id=slot_id)
        if found is None:
            raise NoResultFound(f"Created slot missing after write for slot_id={slot_id}")
        reloaded_team, reloaded_slot = found
        return CreateRotationSlotResult(rotation=refreshed, team=reloaded_team, slot=reloaded_slot)

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_rename_rotation_slot(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    name: str,
    curr_time: datetime,
) -> RenameRotationSlotResult | None:
    """Validates slot name and renames an existing slot (allowing case-only renames)."""
    params = RenameRotationSlotInput(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        name=name,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> RenameRotationSlotResult | None:
        found = find_slot_by_id(rotation=ctx.rotation, slot_id=params.slot_id)
        if found is None:
            return None
        target_team, target_slot = found

        previous_name = target_slot.name
        if previous_name == params.name:
            return RenameRotationSlotResult(
                rotation=ctx.rotation,
                team=target_team,
                slot=target_slot,
                previous_name=previous_name,
            )

        # Allow case-only renames of the same slot while rejecting collisions with sibling slots.
        if any(
            existing.id != target_slot.id and existing.name.lower() == params.name.lower()
            for existing in target_team.slots
        ):
            raise DuplicateRecordError(f"Rotation slot '{params.name}' already exists in team '{target_team.id}'")

        try:
            updated = await team_slot_executors.update_rotation_slot_name(
                session=ctx.session,
                rotation_id=params.rotation_id,
                slot_id=params.slot_id,
                name=params.name,
                curr_time=params.curr_time,
            )
        except IntegrityError as err:
            translated = translate_slot_unique_error(
                err=err,
                team_id=target_team.id,
                name=params.name,
            )
            if translated is not None:
                raise translated from err
            raise

        if not updated:
            return None

        await common_executors.touch_rotation_updated_at(
            session=ctx.session,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
            touch_party=True,
        )
        refreshed = await reload_rotation_after_write(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
        )
        reloaded = find_slot_by_id(rotation=refreshed, slot_id=params.slot_id)
        if reloaded is None:
            raise NoResultFound(f"Renamed slot missing after write for slot_id={params.slot_id}")
        reloaded_team, reloaded_slot = reloaded
        return RenameRotationSlotResult(
            rotation=refreshed,
            team=reloaded_team,
            slot=reloaded_slot,
            previous_name=previous_name,
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_delete_rotation_slot(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    curr_time: datetime,
) -> DeleteRotationSlotResult | None:
    """Deletes a rotation slot while enforcing the running last-slot guard."""
    params = DeleteRotationSlotInput(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> DeleteRotationSlotResult | None:
        found = find_slot_by_id(rotation=ctx.rotation, slot_id=params.slot_id)
        if found is None:
            return None
        target_team, target_slot = found
        target_team_id = target_team.id

        total_slots = sum(len(team.slots) for team in ctx.rotation.teams)
        if ctx.rotation.status is RotationStatus.RUNNING and total_slots <= 1:
            raise RotationLastSlotGuardError(target_kind="slot")

        # Detach the deleted slot snapshot before expire_all() runs during reload.
        ctx.session.expunge(target_slot)
        deleted = await team_slot_executors.delete_rotation_slot_row(
            session=ctx.session,
            rotation_id=params.rotation_id,
            slot_id=params.slot_id,
        )
        if not deleted:
            return None

        await common_executors.touch_rotation_updated_at(
            session=ctx.session,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
            touch_party=True,
        )
        refreshed = await reload_rotation_after_write(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
        )
        reloaded_team = find_team_by_id(rotation=refreshed, team_id=target_team_id)
        if reloaded_team is None:
            raise NoResultFound(f"Parent team missing after slot delete for team_id={target_team_id}")
        return DeleteRotationSlotResult(
            rotation=refreshed,
            team=reloaded_team,
            deleted_slot=target_slot,
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_set_rotation_slot_priorities(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    slot_id: UUIDInput,
    user_ids: Iterable[SnowflakeInput],
    curr_time: datetime,
) -> SetRotationSlotPrioritiesResult | None:
    """Atomically replaces a slot's priority list after verifying roster membership and capacity."""
    params = SetRotationSlotPrioritiesInput(
        rotation_id=rotation_id,
        server_id=server_id,
        slot_id=slot_id,
        user_ids=user_ids,
        curr_time=curr_time,
    )
    if len(params.user_ids) > MAX_SLOT_PRIORITIES:
        raise RotationSlotPriorityCapacityError(
            max_priorities=MAX_SLOT_PRIORITIES,
            requested_count=len(params.user_ids),
        )

    async def _operation(ctx: LockedRotationContext) -> SetRotationSlotPrioritiesResult | None:
        found = find_slot_by_id(rotation=ctx.rotation, slot_id=params.slot_id)
        if found is None:
            return None
        _, target_slot = found
        previous_priority_user_ids = tuple(target_slot.priority_user_ids)
        target_user_ids = tuple(params.user_ids)

        # Verify every requested priority user is a permanent roster member before mutating any rows.
        if target_user_ids:
            permanent_member_ids = await team_slot_executors.select_permanent_member_ids_in_set(
                session=ctx.session,
                rotation_id=params.rotation_id,
                user_ids=target_user_ids,
            )
            non_members = tuple(uid for uid in target_user_ids if uid not in permanent_member_ids)
            if non_members:
                raise RotationPriorityNonMemberError(non_member_user_ids=non_members)

        await team_slot_executors.replace_rotation_slot_priorities(
            session=ctx.session,
            slot_id=params.slot_id,
            user_ids=target_user_ids,
            curr_time=params.curr_time,
        )
        await common_executors.touch_rotation_updated_at(
            session=ctx.session,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
            touch_party=True,
        )
        refreshed = await reload_rotation_after_write(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
        )
        reloaded = find_slot_by_id(rotation=refreshed, slot_id=params.slot_id)
        if reloaded is None:
            raise NoResultFound(f"Slot missing after priority update for slot_id={params.slot_id}")
        _, reloaded_slot = reloaded
        return SetRotationSlotPrioritiesResult(
            rotation=refreshed,
            slot=reloaded_slot,
            priority_user_ids=tuple(reloaded_slot.priority_user_ids),
            previous_priority_user_ids=previous_priority_user_ids,
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )
