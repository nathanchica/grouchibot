from datetime import datetime
from uuid import uuid4

from sqlalchemy.exc import IntegrityError, NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession

from data.client import ClientCacheScope
from data.common.errors import PartyChannelAlreadyAssignedError
from data.common.types import UNSET, SnowflakeInput, UnsetType, UUIDInput
from data.party.constants import PartyAccess, PartyCategory, PartyKind
from data.party.models import Party, PartyLeader
from data.rotation.cache import (
    delete_cached_channel_binding,
    run_rotation_channel_mutation,
    sync_cached_party_channel_binding,
)
from data.rotation.constants import ROTATION_DEFAULT_TEAM_NAME, RotationStatus
from data.rotation.executors import common as common_executors
from data.rotation.executors import rotations as rotation_executors
from data.rotation.models import Rotation, RotationTeam
from data.rotation.mutation_handlers.common import (
    LockedRotationContext,
    reload_rotation_after_write,
    run_locked_rotation_tx,
    translate_rotation_unique_error,
)
from data.rotation.validators import (
    CreateRotationInput,
    DeleteRotationInput,
    UpdateRotationInput,
)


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
        conflict = await common_executors.select_channel_binding_by_channel_id(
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
            return await rotation_executors.insert_rotation(session=session, rotation=rotation)
        except IntegrityError as err:
            translated = translate_rotation_unique_error(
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

    async def _operation(ctx: LockedRotationContext) -> Rotation:
        if not params.has_metadata_changes:
            return ctx.rotation

        if not isinstance(params.channel_id, UnsetType):
            conflict = await common_executors.select_channel_binding_by_channel_id(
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
            updated = await rotation_executors.update_rotation_party_row(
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
            translated = translate_rotation_unique_error(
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

        await common_executors.touch_rotation_updated_at(
            session=ctx.session,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
            touch_party=False,
            clear_sticky_message_id=channel_changed,
        )

        return await reload_rotation_after_write(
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

    return await run_locked_rotation_tx(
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
        return await rotation_executors.delete_rotation_row(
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
