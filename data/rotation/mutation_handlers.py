from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy.exc import IntegrityError, NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession

from data.client import ClientCacheScope
from data.common.errors import (
    DuplicateRecordError,
    PartyCapacityError,
    PartyChannelAlreadyAssignedError,
    PartyLeaderCapacityError,
    is_unique_violation,
)
from data.common.retry import run_transaction
from data.common.types import UNSET, SnowflakeInput, UnsetType, UUIDInput
from data.party.constants import (
    PARTY_MAX_LEADERS,
    PARTY_MAX_MEMBERS,
    PartyAccess,
    PartyCategory,
    PartyKind,
    PartyMembershipType,
)
from data.party.models import Party, PartyLeader, PartyMember
from data.rotation import executors
from data.rotation.cache import (
    delete_cached_channel_binding,
    run_rotation_channel_mutation,
    sync_cached_party_channel_binding,
)
from data.rotation.constants import ROTATION_DEFAULT_TEAM_NAME, RotationStatus
from data.rotation.models import Rotation, RotationTeam
from data.rotation.types import (
    CreateRotationLeadersResult,
    CreateRotationMembersResult,
    DeleteRotationLeadersResult,
    RemoveRotationMemberResult,
)
from data.rotation.validators import (
    CreateRotationInput,
    CreateRotationMembersInput,
    DeleteRotationInput,
    RemoveRotationMemberInput,
    RotationLeadersInput,
    UpdateRotationInput,
)


def _translate_rotation_unique_error(
    *,
    err: IntegrityError,
    server_id: int,
    alias: str | UnsetType = UNSET,
    role_id: int | UnsetType | None = UNSET,
    channel_id: int | UnsetType | None = UNSET,
) -> DuplicateRecordError | None:
    """Translates PostgreSQL unique constraint violations on `parties` into domain errors."""
    if is_unique_violation(exc=err, constraint_name="uq_parties_server_id_alias"):
        alias_label = "" if isinstance(alias, UnsetType) else alias
        return DuplicateRecordError(f"Rotation alias '{alias_label}' already exists in server '{server_id}'")
    if is_unique_violation(exc=err, constraint_name="uq_parties_server_role_id"):
        role_label = "" if isinstance(role_id, UnsetType) else role_id
        return DuplicateRecordError(f"Rotation role_id '{role_label}' is already assigned in server '{server_id}'")
    if is_unique_violation(exc=err, constraint_name="uq_parties_server_channel_id"):
        if isinstance(channel_id, int) and not isinstance(channel_id, bool):
            # uq_parties_server_channel_id spans both standard parties and rotations,
            # so the winning owner's kind is unknown when a concurrent insert/update races.
            return PartyChannelAlreadyAssignedError(
                channel_id=channel_id,
                owner_alias=None,
                owner_party_kind=None,
            )
        return DuplicateRecordError(f"Channel is already assigned in server '{server_id}'")
    if is_unique_violation(exc=err):
        return DuplicateRecordError("Duplicate rotation record")
    return None


@dataclass(frozen=True, slots=True)
class _LockedRotationContext:
    """Holds the locked `Rotation` row and active session for a single transaction."""

    session: AsyncSession
    curr_time: datetime
    rotation: Rotation


async def _run_locked_rotation_tx[T](
    *,
    rotation_id: UUID,
    server_id: int,
    curr_time: datetime,
    operation: Callable[[_LockedRotationContext], Awaitable[T]],
    channel_cache_on_commit: Callable[[T | None, ClientCacheScope], None] | None = None,
) -> T | None:
    """Locks the rotation row for update and runs `operation`, optionally syncing the channel cache."""

    async def _write(session: AsyncSession) -> T | None:
        locked = await executors.lock_rotation_for_update(
            session=session,
            rotation_id=rotation_id,
            server_id=server_id,
        )
        if locked is None:
            return None

        ctx = _LockedRotationContext(
            session=session,
            curr_time=curr_time,
            rotation=locked,
        )
        return await operation(ctx)

    op_qualname = getattr(operation, "__qualname__", "").split(".<locals>.", maxsplit=1)[0]
    op_name = f"{operation.__module__}.{op_qualname}" if op_qualname else None
    if channel_cache_on_commit is not None:
        return await run_rotation_channel_mutation(
            server_id=server_id,
            operation=_write,
            on_commit=channel_cache_on_commit,
            operation_name=op_name,
        )
    return await run_transaction(_write, operation_name=op_name)


async def _reload_rotation_after_write(
    *,
    session: AsyncSession,
    server_id: int,
    rotation_id: UUID,
) -> Rotation:
    """Expires the session identity map and reloads `Rotation` with all relationships after a write."""
    session.expire_all()
    reloaded = await executors.select_rotation(
        session=session,
        server_id=server_id,
        rotation_id=rotation_id,
    )
    if reloaded is None:
        raise NoResultFound(f"Rotation missing after write for rotation_id={rotation_id}, server_id={server_id}")
    return reloaded


async def handle_create_rotation(
    *,
    server_id: SnowflakeInput,
    name: str,
    alias: str,
    creator_id: SnowflakeInput,
    channel_id: SnowflakeInput,
    curr_time: datetime,
    access: PartyAccess | str = PartyAccess.PUBLIC,
    description: str | None = None,
    role_id: SnowflakeInput | None = None,
) -> Rotation:
    """Validates inputs and creates a rotation with backing `Party`, initial leader, and `Team 1`."""
    params = CreateRotationInput(
        server_id=server_id,
        name=name,
        alias=alias,
        creator_id=creator_id,
        channel_id=channel_id,
        curr_time=curr_time,
        access=access,
        description=description,
        role_id=role_id,
    )

    rotation_id = uuid4()

    async def _write(session: AsyncSession) -> Rotation:
        conflict = await executors.select_channel_binding_by_channel_id(
            session=session,
            server_id=params.server_id,
            channel_id=params.channel_id,
        )
        if conflict is not None:
            raise PartyChannelAlreadyAssignedError(
                channel_id=params.channel_id,
                owner_alias=conflict.alias,
                owner_party_kind=conflict.party_kind.value,
            )

        party = Party(
            id=rotation_id,
            server_id=params.server_id,
            name=params.name,
            alias=params.alias,
            category=PartyCategory.TRAINING,
            access=params.access,
            party_kind=PartyKind.ROTATION,
            description=params.description,
            role_id=params.role_id,
            channel_id=params.channel_id,
            created_by=params.creator_id,
            created_at=params.curr_time,
            updated_at=params.curr_time,
            leaders=[
                PartyLeader(
                    party_id=rotation_id,
                    user_id=params.creator_id,
                    promoted_at=params.curr_time,
                )
            ],
            members=[],
        )
        rotation = Rotation(
            id=rotation_id,
            server_id=params.server_id,
            party_kind=PartyKind.ROTATION,
            status=RotationStatus.STOPPED,
            horizon_end_utc=None,
            sticky_message_id=None,
            started_at=None,
            created_at=params.curr_time,
            updated_at=params.curr_time,
            party=party,
            teams=[
                RotationTeam(
                    rotation_id=rotation_id,
                    name=ROTATION_DEFAULT_TEAM_NAME,
                    created_at=params.curr_time,
                    updated_at=params.curr_time,
                )
            ],
        )
        try:
            return await executors.insert_rotation(session=session, rotation=rotation)
        except IntegrityError as err:
            translated = _translate_rotation_unique_error(
                err=err,
                server_id=params.server_id,
                alias=params.alias,
                role_id=params.role_id,
                channel_id=params.channel_id,
            )
            if translated is not None:
                raise translated from err
            raise

    return await run_rotation_channel_mutation(
        server_id=params.server_id,
        operation=_write,
        on_commit=lambda created, scope: sync_cached_party_channel_binding(
            party=created.party,
            rotation_status=created.status,
            scope=scope,
        ),
    )


async def handle_update_rotation(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    curr_time: datetime,
    name: str | UnsetType = UNSET,
    alias: str | UnsetType = UNSET,
    access: PartyAccess | str | UnsetType = UNSET,
    description: str | UnsetType | None = UNSET,
    role_id: SnowflakeInput | UnsetType | None = UNSET,
    channel_id: SnowflakeInput | UnsetType = UNSET,
) -> Rotation | None:
    """Validates partial rotation metadata or channel edits and updates the backing `Party` transactionally."""
    params = UpdateRotationInput(
        rotation_id=rotation_id,
        server_id=server_id,
        curr_time=curr_time,
        name=name,
        alias=alias,
        access=access,
        description=description,
        role_id=role_id,
        channel_id=channel_id,
    )

    async def _operation(ctx: _LockedRotationContext) -> Rotation:
        if not params.has_metadata_changes:
            return ctx.rotation

        if not isinstance(params.channel_id, UnsetType):
            conflict = await executors.select_channel_binding_by_channel_id(
                session=ctx.session,
                server_id=params.server_id,
                channel_id=params.channel_id,
                exclude_party_id=params.rotation_id,
            )
            if conflict is not None:
                raise PartyChannelAlreadyAssignedError(
                    channel_id=params.channel_id,
                    owner_alias=conflict.alias,
                    owner_party_kind=conflict.party_kind.value,
                )

        channel_changed = not isinstance(params.channel_id, UnsetType) and (
            params.channel_id != ctx.rotation.party.channel_id
        )

        try:
            updated = await executors.update_rotation_party_row(
                session=ctx.session,
                rotation_id=params.rotation_id,
                server_id=params.server_id,
                curr_time=params.curr_time,
                name=params.name,
                alias=params.alias,
                access=params.access,
                description=params.description,
                role_id=params.role_id,
                channel_id=params.channel_id,
            )
        except IntegrityError as err:
            translated = _translate_rotation_unique_error(
                err=err,
                server_id=params.server_id,
                alias=params.alias,
                role_id=params.role_id,
                channel_id=params.channel_id,
            )
            if translated is not None:
                raise translated from err
            raise

        if not updated:
            raise NoResultFound(
                f"Rotation party missing during update for rotation_id={params.rotation_id}, "
                f"server_id={params.server_id}"
            )

        await executors.touch_rotation_updated_at(
            session=ctx.session,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
            touch_party=False,
            clear_sticky_message_id=channel_changed,
        )

        return await _reload_rotation_after_write(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
        )

    touches_channel_cache = not isinstance(params.channel_id, UnsetType) or not isinstance(params.alias, UnsetType)

    def _sync_channel_cache(updated_rotation: Rotation | None, scope: ClientCacheScope) -> None:
        if updated_rotation is not None:
            sync_cached_party_channel_binding(
                party=updated_rotation.party,
                rotation_status=updated_rotation.status,
                scope=scope,
            )

    return await _run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
        channel_cache_on_commit=_sync_channel_cache if touches_channel_cache else None,
    )


async def handle_delete_rotation(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
) -> Rotation | None:
    """Validates IDs, deletes a rotation transactionally, and removes its channel cache binding."""
    params = DeleteRotationInput(rotation_id=rotation_id, server_id=server_id)

    async def _write(session: AsyncSession) -> Rotation | None:
        return await executors.delete_rotation_row(
            session=session,
            rotation_id=params.rotation_id,
            server_id=params.server_id,
        )

    def _on_commit(deleted: Rotation | None, scope: ClientCacheScope) -> None:
        if deleted is not None and deleted.party.channel_id is not None:
            delete_cached_channel_binding(
                server_id=deleted.server_id,
                party_id=deleted.id,
                channel_id=deleted.party.channel_id,
                scope=scope,
            )

    return await run_rotation_channel_mutation(
        server_id=params.server_id,
        operation=_write,
        on_commit=_on_commit,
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

    async def _operation(ctx: _LockedRotationContext) -> CreateRotationMembersResult:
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
        await executors.insert_rotation_member_rows(session=ctx.session, members=new_rows)
        await executors.touch_rotation_updated_at(
            session=ctx.session,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
            touch_party=True,
        )

        refreshed = await _reload_rotation_after_write(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
        )
        return CreateRotationMembersResult(
            rotation=refreshed,
            created_user_ids=tuple(to_create),
            skipped_user_ids=skipped_ids,
        )

    return await _run_locked_rotation_tx(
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

    async def _operation(ctx: _LockedRotationContext) -> RemoveRotationMemberResult:
        removed = await executors.delete_rotation_member_row(
            session=ctx.session,
            rotation_id=params.rotation_id,
            user_id=params.user_id,
        )
        priorities_deleted = await executors.delete_rotation_slot_priorities_for_user(
            session=ctx.session,
            rotation_id=params.rotation_id,
            user_id=params.user_id,
        )
        cleared_seed_slot_ids = await executors.clear_rotation_slot_seeds_for_user(
            session=ctx.session,
            rotation_id=params.rotation_id,
            user_id=params.user_id,
            curr_time=params.curr_time,
        )
        vacated_shifts = await executors.vacate_rotation_shifts_for_user(
            session=ctx.session,
            rotation_id=params.rotation_id,
            user_id=params.user_id,
            curr_time=params.curr_time,
        )

        changed = bool(removed or priorities_deleted > 0 or cleared_seed_slot_ids or vacated_shifts)
        if not changed:
            return RemoveRotationMemberResult(rotation=ctx.rotation, removed=False)

        await executors.touch_rotation_updated_at(
            session=ctx.session,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
            touch_party=True,
        )
        refreshed = await _reload_rotation_after_write(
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

    return await _run_locked_rotation_tx(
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

    async def _operation(ctx: _LockedRotationContext) -> CreateRotationLeadersResult:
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
        await executors.insert_rotation_leader_rows(session=ctx.session, leaders=leader_rows)
        await executors.touch_rotation_updated_at(
            session=ctx.session,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
            touch_party=True,
        )

        refreshed = await _reload_rotation_after_write(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
        )
        return CreateRotationLeadersResult(
            rotation=refreshed,
            created_user_ids=tuple(to_create),
            skipped_user_ids=skipped_ids,
        )

    return await _run_locked_rotation_tx(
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

    async def _operation(ctx: _LockedRotationContext) -> DeleteRotationLeadersResult:
        existing_leader_ids = set(ctx.rotation.party.leader_ids)
        to_delete = [uid for uid in params.user_ids if uid in existing_leader_ids]
        skipped_ids = tuple(uid for uid in params.user_ids if uid not in existing_leader_ids)

        if not to_delete:
            return DeleteRotationLeadersResult(
                rotation=ctx.rotation,
                deleted_user_ids=(),
                skipped_user_ids=skipped_ids,
            )

        deleted_list = await executors.delete_rotation_leader_rows(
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

        await executors.touch_rotation_updated_at(
            session=ctx.session,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
            touch_party=True,
        )
        refreshed = await _reload_rotation_after_write(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
        )
        return DeleteRotationLeadersResult(
            rotation=refreshed,
            deleted_user_ids=deleted_ids,
            skipped_user_ids=skipped_ids,
        )

    return await _run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )
