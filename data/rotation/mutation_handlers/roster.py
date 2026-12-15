from collections.abc import Iterable
from datetime import datetime

from data.common.errors import PartyCapacityError, PartyLeaderCapacityError
from data.common.types import SnowflakeInput, UUIDInput
from data.party.constants import PARTY_MAX_LEADERS, PARTY_MAX_MEMBERS, PartyMembershipType
from data.party.models import PartyLeader, PartyMember
from data.rotation.executors import common as common_executors
from data.rotation.executors import roster as roster_executors
from data.rotation.mutation_handlers.common import (
    LockedRotationContext,
    reload_rotation_after_write,
    run_locked_rotation_tx,
)
from data.rotation.types import (
    CreateRotationLeadersResult,
    CreateRotationMembersResult,
    DeleteRotationLeadersResult,
    RemoveRotationMemberResult,
)
from data.rotation.validators import (
    CreateRotationMembersInput,
    RemoveRotationMemberInput,
    RotationLeadersInput,
)


async def handle_create_rotation_members(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    user_ids: Iterable[SnowflakeInput],
    curr_time: datetime,
) -> CreateRotationMembersResult | None:
    """Validates member user IDs, enforces `PARTY_MAX_MEMBERS`, and adds permanent roster members."""
    params = CreateRotationMembersInput(
        rotation_id=rotation_id,
        server_id=server_id,
        user_ids=user_ids,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> CreateRotationMembersResult:
        # Only permanent rows belong to the rotation roster; stray temporary rows are excluded from
        # skip/capacity checks and converted to permanent if re-added below.
        existing_member_ids = {
            member.user_id
            for member in ctx.rotation.party.members
            if member.membership_type == PartyMembershipType.PERMANENT
        }
        to_create = [uid for uid in params.user_ids if uid not in existing_member_ids]
        skipped_ids = tuple(uid for uid in params.user_ids if uid in existing_member_ids)

        if to_create and len(existing_member_ids) + len(to_create) > PARTY_MAX_MEMBERS:
            raise PartyCapacityError(
                max_members=PARTY_MAX_MEMBERS,
                current_count=len(existing_member_ids),
                requested_count=len(to_create),
            )

        if not to_create:
            return CreateRotationMembersResult(
                rotation=ctx.rotation,
                created_user_ids=(),
                skipped_user_ids=skipped_ids,
            )

        new_rows = [
            PartyMember(
                party_id=params.rotation_id,
                user_id=uid,
                membership_type=PartyMembershipType.PERMANENT,
                bio=None,
                joined_at=params.curr_time,
                expires_at=None,
            )
            for uid in to_create
        ]
        await roster_executors.insert_rotation_member_rows(session=ctx.session, members=new_rows)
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
        return CreateRotationMembersResult(
            rotation=refreshed,
            created_user_ids=tuple(to_create),
            skipped_user_ids=skipped_ids,
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_remove_rotation_member(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    curr_time: datetime,
) -> RemoveRotationMemberResult | None:
    """Atomically removes a user from a rotation roster, slot priorities, pre-start seeds, and shifts."""
    params = RemoveRotationMemberInput(
        rotation_id=rotation_id,
        server_id=server_id,
        user_id=user_id,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> RemoveRotationMemberResult:
        removed = await roster_executors.delete_rotation_member_row(
            session=ctx.session,
            rotation_id=params.rotation_id,
            user_id=params.user_id,
        )
        priorities_deleted = await roster_executors.delete_rotation_slot_priorities_for_user(
            session=ctx.session,
            rotation_id=params.rotation_id,
            user_id=params.user_id,
        )
        cleared_seed_slot_ids = await roster_executors.clear_rotation_slot_seeds_for_user(
            session=ctx.session,
            rotation_id=params.rotation_id,
            user_id=params.user_id,
            curr_time=params.curr_time,
        )
        vacated_shifts = await roster_executors.vacate_rotation_shifts_for_user(
            session=ctx.session,
            rotation_id=params.rotation_id,
            user_id=params.user_id,
            curr_time=params.curr_time,
        )

        changed = bool(removed or priorities_deleted > 0 or cleared_seed_slot_ids or vacated_shifts)
        if not changed:
            return RemoveRotationMemberResult(rotation=ctx.rotation, removed=False)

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
        return RemoveRotationMemberResult(
            rotation=refreshed,
            removed=removed,
            priorities_deleted=priorities_deleted,
            cleared_seed_slot_ids=tuple(cleared_seed_slot_ids),
            vacated_shifts=tuple(vacated_shifts),
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_create_rotation_leaders(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    user_ids: Iterable[SnowflakeInput],
    curr_time: datetime,
) -> CreateRotationLeadersResult | None:
    """Validates leader IDs, enforces `PARTY_MAX_LEADERS`, and inserts new leader rows."""
    params = RotationLeadersInput(
        rotation_id=rotation_id,
        server_id=server_id,
        user_ids=user_ids,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> CreateRotationLeadersResult:
        existing_leader_ids = set(ctx.rotation.party.leader_ids)
        to_create = [uid for uid in params.user_ids if uid not in existing_leader_ids]
        skipped_ids = tuple(uid for uid in params.user_ids if uid in existing_leader_ids)

        if to_create and len(existing_leader_ids) + len(to_create) > PARTY_MAX_LEADERS:
            raise PartyLeaderCapacityError(
                max_leaders=PARTY_MAX_LEADERS,
                current_count=len(existing_leader_ids),
                requested_count=len(to_create),
            )

        if not to_create:
            return CreateRotationLeadersResult(
                rotation=ctx.rotation,
                created_user_ids=(),
                skipped_user_ids=skipped_ids,
            )

        leader_rows = [
            PartyLeader(
                party_id=params.rotation_id,
                user_id=uid,
                promoted_at=params.curr_time,
            )
            for uid in to_create
        ]
        await roster_executors.insert_rotation_leader_rows(session=ctx.session, leaders=leader_rows)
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
        return CreateRotationLeadersResult(
            rotation=refreshed,
            created_user_ids=tuple(to_create),
            skipped_user_ids=skipped_ids,
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_delete_rotation_leaders(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    user_ids: Iterable[SnowflakeInput],
    curr_time: datetime,
) -> DeleteRotationLeadersResult | None:
    """Validates leader IDs and deletes matching leader rows from a rotation (leaderless allowed)."""
    params = RotationLeadersInput(
        rotation_id=rotation_id,
        server_id=server_id,
        user_ids=user_ids,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> DeleteRotationLeadersResult:
        existing_leader_ids = set(ctx.rotation.party.leader_ids)
        to_delete = [uid for uid in params.user_ids if uid in existing_leader_ids]
        skipped_ids = tuple(uid for uid in params.user_ids if uid not in existing_leader_ids)

        if not to_delete:
            return DeleteRotationLeadersResult(
                rotation=ctx.rotation,
                deleted_user_ids=(),
                skipped_user_ids=skipped_ids,
            )

        deleted_list = await roster_executors.delete_rotation_leader_rows(
            session=ctx.session,
            rotation_id=params.rotation_id,
            user_ids=to_delete,
        )
        deleted_set = set(deleted_list)
        deleted_ids = tuple(uid for uid in to_delete if uid in deleted_set)
        skipped_ids = tuple(uid for uid in params.user_ids if uid not in deleted_set)

        if not deleted_ids:
            return DeleteRotationLeadersResult(
                rotation=ctx.rotation,
                deleted_user_ids=(),
                skipped_user_ids=skipped_ids,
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
        return DeleteRotationLeadersResult(
            rotation=refreshed,
            deleted_user_ids=deleted_ids,
            skipped_user_ids=skipped_ids,
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )
