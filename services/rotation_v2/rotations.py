"""Rotation v2 CRUD service orchestration (create, role update, edit, channel move, delete)."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from data.common.validators import ensure_utc_datetime, validate_positive_snowflake
from data.rotation_v2.constants import (
    RotationAccess,
    RotationCheckinStatus,
    RotationFillStatus,
    RotationPlaytimeEndReason,
    RotationStatus,
)
from data.rotation_v2.errors import (
    RotationAliasAlreadyExistsError,
    RotationChannelAlreadyBoundError,
    RotationRoleAlreadyAssignedError,
)
from data.rotation_v2.protocols import RotationUnitOfWork, RotationUnitOfWorkFactory
from data.rotation_v2.types import (
    RotationCheckinRecord,
    RotationFillRequestRecord,
    RotationPlaytimeSessionRecord,
    RotationRecord,
    RotationSummary,
    RotationTeamRecord,
)
from data.rotation_v2.uow import run_uow_with_retry
from data.rotation_v2.validators import (
    CreateRotationInput,
    CreateTeamInput,
    RosterUsersInput,
    UpdateFillRequestProgressInput,
    UpdateRotationInput,
)
from services.rotation_v2.common import (
    RotationActor,
    RotationRef,
    build_get_rotation_input,
    collect_active_prompt_message_ids_in_uow,
    ensure_leader_or_admin_in_uow,
    ensure_server_admin,
    raise_rotation_not_found,
    resolve_effect_dispatcher,
    resolve_rotation_in_uow,
    to_channel_binding,
    validate_rotation_access,
    validate_rotation_alias,
    validate_rotation_description,
    validate_rotation_name,
)
from services.rotation_v2.constants import ROTATION_DEFAULT_TEAM_NAME
from services.rotation_v2.effects import (
    DeleteChannelBindingEffect,
    EffectDispatchResult,
    PutChannelBindingEffect,
    RotationEffectDispatcher,
    RotationPostCommitEffect,
    StickyBoardEffect,
)
from services.rotation_v2.errors import RotationV2ServiceError
from services.rotation_v2.grid import resolve_utc_now
from utils.types import UNSET, UnsetType


@dataclass(frozen=True, slots=True)
class CreateRotationSpec:
    """Validated input specification for creating a channel-bound rotation."""

    channel_id: int
    name: str
    alias: str
    access: RotationAccess = RotationAccess.PUBLIC
    description: str | None = None
    role_id: int | None = None


@dataclass(frozen=True, slots=True)
class EditRotationSpec:
    """Partial update specification for editing rotation metadata."""

    name: str | UnsetType = UNSET
    alias: str | UnsetType = UNSET
    access: RotationAccess | UnsetType = UNSET
    description: str | UnsetType | None = UNSET


@dataclass(frozen=True, slots=True)
class CreateRotationResult:
    """Outcome of creating a rotation with its initial leader and default `Team 1`."""

    rotation: RotationRecord
    default_team: RotationTeamRecord
    leader_ids: tuple[int, ...]
    effect_result: EffectDispatchResult


@dataclass(frozen=True, slots=True)
class RotationEditContext:
    """Authorized rotation snapshot loaded before opening an edit form."""

    rotation: RotationRecord


@dataclass(frozen=True, slots=True)
class EditRotationResult:
    """Outcome of editing rotation settings."""

    previous: RotationRecord
    rotation: RotationRecord
    changed: bool
    alias_changed: bool
    effect_result: EffectDispatchResult


@dataclass(frozen=True, slots=True)
class MoveRotationChannelResult:
    """Outcome of moving a rotation binding to a different channel or thread."""

    previous: RotationRecord
    rotation: RotationRecord
    previous_channel_id: int
    changed: bool
    effect_result: EffectDispatchResult
    cleared_fill_message_ids: tuple[int, ...] = ()
    cleared_checkin_message_ids: tuple[int, ...] = ()
    repost_fills: tuple[RotationFillRequestRecord, ...] = ()
    repost_checkins: tuple[RotationCheckinRecord, ...] = ()


@dataclass(frozen=True, slots=True)
class RotationDeleteContext:
    """Authorized rotation summary loaded before delete confirmation."""

    summary: RotationSummary


@dataclass(frozen=True, slots=True)
class DeleteRotationResult:
    """Outcome of deleting a rotation after closing any active playtime sessions."""

    rotation: RotationRecord
    closed_sessions: tuple[RotationPlaytimeSessionRecord, ...]
    effect_result: EffectDispatchResult
    deleted_fill_message_ids: tuple[int, ...] = ()
    deleted_checkin_message_ids: tuple[int, ...] = ()


async def create_rotation(
    *,
    server_id: int,
    actor: RotationActor,
    spec: CreateRotationSpec,
    now_utc: datetime | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> CreateRotationResult:
    """Creates a stopped rotation with `actor` as initial leader and default `Team 1`."""
    # Phase 1: Validate caller permissions and metadata before acquiring the per-server cache lock.
    validate_positive_snowflake(value=server_id, field_name="server_id")
    ensure_server_admin(actor=actor, action="create")
    validate_positive_snowflake(value=spec.channel_id, field_name="channel_id")
    if spec.role_id is not None:
        validate_positive_snowflake(value=spec.role_id, field_name="role_id")
    validated_name = validate_rotation_name(name=spec.name)
    validated_alias = validate_rotation_alias(alias=spec.alias, check_reserved=True)
    validated_access = validate_rotation_access(access=spec.access)
    validated_description = validate_rotation_description(description=spec.description)

    resolved_dispatcher = resolve_effect_dispatcher(dispatcher=dispatcher)

    # Phase 2: Create rotation, initial leader, and default team atomically under the cache lock.
    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[tuple[RotationRecord, RotationTeamRecord, tuple[int, ...]], tuple[RotationPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        try:
            rotation = await uow.rotations.create(
                CreateRotationInput(
                    server_id=server_id,
                    channel_id=spec.channel_id,
                    name=validated_name,
                    alias=validated_alias,
                    created_by=actor.user_id,
                    curr_time=now,
                    access=validated_access,
                    description=validated_description,
                    role_id=spec.role_id,
                )
            )
        except RotationAliasAlreadyExistsError as err:
            raise RotationV2ServiceError.alias_already_exists(alias=err.alias) from err
        except RotationChannelAlreadyBoundError as err:
            raise RotationV2ServiceError.channel_already_bound(
                channel_id=err.channel_id,
                conflict_alias=err.owner_alias,
            ) from err
        except RotationRoleAlreadyAssignedError as err:
            raise RotationV2ServiceError.role_already_assigned(role_id=err.role_id) from err

        leader_batch = await uow.roster.add_leaders(
            RosterUsersInput(
                rotation_id=rotation.id,
                server_id=server_id,
                user_ids=(actor.user_id,),
                curr_time=now,
            )
        )
        default_team = await uow.structure.create_team(
            CreateTeamInput(
                rotation_id=rotation.id,
                server_id=server_id,
                name=ROTATION_DEFAULT_TEAM_NAME,
                curr_time=now,
            )
        )
        await uow.commit()
        effects: tuple[RotationPostCommitEffect, ...] = (
            PutChannelBindingEffect(binding=to_channel_binding(rotation=rotation)),
        )
        return (rotation, default_team, leader_batch.changed_user_ids), effects

    (rotation, default_team, leader_ids), effect_result = await resolved_dispatcher.run_channel_mutation(
        server_id=server_id,
        operation=_operation,
        operation_name="rotation_v2.create_rotation",
        uow_factory=uow_factory,
    )
    return CreateRotationResult(
        rotation=rotation,
        default_team=default_team,
        leader_ids=leader_ids,
        effect_result=effect_result,
    )


async def set_rotation_role_id(
    *,
    server_id: int,
    rotation_id: UUID,
    role_id: int | None,
    now_utc: datetime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> RotationRecord:
    """Persists or clears the Discord role ID linked to a rotation."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    if role_id is not None:
        validate_positive_snowflake(value=role_id, field_name="role_id")

    async def _operation(uow: RotationUnitOfWork) -> RotationRecord:
        now = resolve_utc_now(curr_time=now_utc)
        locked = await uow.rotations.lock_for_update(server_id=server_id, rotation_id=rotation_id)
        if locked is None:
            raise RotationV2ServiceError.rotation_not_found(rotation_id=rotation_id)
        if locked.role_id == role_id:
            return locked
        try:
            updated = await uow.rotations.update(
                UpdateRotationInput(
                    rotation_id=locked.id,
                    server_id=server_id,
                    curr_time=now,
                    role_id=role_id,
                )
            )
        except RotationRoleAlreadyAssignedError as err:
            raise RotationV2ServiceError.role_already_assigned(role_id=err.role_id) from err
        await uow.commit()
        return updated

    return await run_uow_with_retry(
        _operation,
        uow_factory=uow_factory,
        operation_name="rotation_v2.set_rotation_role_id",
    )


async def prepare_rotation_edit(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> RotationEditContext:
    """Loads a rotation and verifies leader/admin access before opening an edit form."""
    build_get_rotation_input(server_id=server_id, ref=rotation)

    async def _operation(uow: RotationUnitOfWork) -> RotationEditContext:
        loaded = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=False,
            action="edit",
        )
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=loaded,
            actor=actor,
            action="edit",
        )
        return RotationEditContext(rotation=loaded)

    return await run_uow_with_retry(
        _operation,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.prepare_rotation_edit",
    )


async def edit_rotation(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    spec: EditRotationSpec,
    now_utc: datetime | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> EditRotationResult:
    """Validates partial metadata edits, persists changes, and updates channel cache on alias change."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    validated_name: str | UnsetType = (
        UNSET if isinstance(spec.name, UnsetType) else validate_rotation_name(name=spec.name)
    )
    validated_alias: str | UnsetType = (
        UNSET if isinstance(spec.alias, UnsetType) else validate_rotation_alias(alias=spec.alias, check_reserved=True)
    )
    validated_access: RotationAccess | UnsetType = (
        UNSET if isinstance(spec.access, UnsetType) else validate_rotation_access(access=spec.access)
    )
    validated_description: str | UnsetType | None = (
        UNSET
        if isinstance(spec.description, UnsetType)
        else validate_rotation_description(description=spec.description)
    )
    resolved_dispatcher = resolve_effect_dispatcher(dispatcher=dispatcher)

    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[tuple[RotationRecord, RotationRecord, bool, bool], tuple[RotationPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        previous = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=True,
            action="edit",
        )
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=previous,
            actor=actor,
            action="edit",
        )

        # Compare only explicitly provided fields so unchanged edits return without writing or committing.
        has_name_change = not isinstance(validated_name, UnsetType) and validated_name != previous.name
        has_alias_change = not isinstance(validated_alias, UnsetType) and validated_alias != previous.alias
        has_access_change = not isinstance(validated_access, UnsetType) and validated_access is not previous.access
        has_description_change = (
            not isinstance(validated_description, UnsetType) and validated_description != previous.description
        )
        if not (has_name_change or has_alias_change or has_access_change or has_description_change):
            return (previous, previous, False, False), ()

        try:
            updated = await uow.rotations.update(
                UpdateRotationInput(
                    rotation_id=previous.id,
                    server_id=server_id,
                    curr_time=now,
                    name=validated_name if has_name_change else UNSET,
                    alias=validated_alias if has_alias_change else UNSET,
                    access=validated_access if has_access_change else UNSET,
                    description=validated_description if has_description_change else UNSET,
                )
            )
        except RotationAliasAlreadyExistsError as err:
            raise RotationV2ServiceError.alias_already_exists(alias=err.alias) from err

        await uow.commit()
        alias_changed = updated.alias != previous.alias
        effects: tuple[RotationPostCommitEffect, ...] = (
            (PutChannelBindingEffect(binding=to_channel_binding(rotation=updated)),) if alias_changed else ()
        )
        return (previous, updated, True, alias_changed), effects

    (previous, updated, changed, alias_changed), effect_result = await resolved_dispatcher.run_channel_mutation(
        server_id=server_id,
        operation=_operation,
        operation_name="rotation_v2.edit_rotation",
        uow_factory=uow_factory,
    )
    return EditRotationResult(
        previous=previous,
        rotation=updated,
        changed=changed,
        alias_changed=alias_changed,
        effect_result=effect_result,
    )


async def move_rotation_channel(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    new_channel_id: int,
    now_utc: datetime | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> MoveRotationChannelResult:
    """Moves a rotation's bound channel/thread and clears any old-channel sticky message ID."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    validate_positive_snowflake(value=new_channel_id, field_name="new_channel_id")
    ensure_server_admin(actor=actor, action="channel")
    resolved_dispatcher = resolve_effect_dispatcher(dispatcher=dispatcher)

    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[
        tuple[
            RotationRecord,
            RotationRecord,
            bool,
            tuple[int, ...],
            tuple[int, ...],
            tuple[RotationFillRequestRecord, ...],
            tuple[RotationCheckinRecord, ...],
        ],
        tuple[RotationPostCommitEffect, ...],
    ]:
        now = resolve_utc_now(curr_time=now_utc)
        previous = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=True,
            action="channel",
        )
        if previous.channel_id == new_channel_id:
            return (previous, previous, False, (), (), (), ()), ()

        try:
            updated = await uow.rotations.update(
                UpdateRotationInput(
                    rotation_id=previous.id,
                    server_id=server_id,
                    curr_time=now,
                    channel_id=new_channel_id,
                )
            )
        except RotationChannelAlreadyBoundError as err:
            raise RotationV2ServiceError.channel_already_bound(
                channel_id=err.channel_id,
                conflict_alias=err.owner_alias,
            ) from err

        # Clear the old channel's sticky_message_id so it is never reused in the new channel.
        if previous.sticky_message_id is not None:
            updated = await uow.rotations.set_sticky_message_id(
                server_id=server_id,
                rotation_id=updated.id,
                sticky_message_id=None,
                curr_time=now,
            )

        # Clear active fill/check-in message IDs pointing to the old channel and return both
        # old message IDs (for deletion) and updated records (for reposting in the new channel
        # so active check-ins and exhausted cover cards are not orphaned).
        cleared_fill_ids: list[int] = []
        cleared_checkin_ids: list[int] = []
        repost_fills: list[RotationFillRequestRecord] = []
        repost_checkins: list[RotationCheckinRecord] = []
        if previous.status is RotationStatus.RUNNING:
            active_fills = await uow.fills.list_active_for_rotation(rotation_id=updated.id)
            for fill in active_fills:
                if fill.prompt_message_id is not None:
                    updated_fill = await uow.fills.update_progress(
                        UpdateFillRequestProgressInput(
                            fill_request_id=fill.id,
                            curr_time=now,
                            prompt_message_id=None,
                        )
                    )
                    # Only treat the old message as cleared when the row was still active and updated.
                    if updated_fill.status is RotationFillStatus.ACTIVE:
                        cleared_fill_ids.append(fill.prompt_message_id)
                        if ensure_utc_datetime(updated_fill.gap_end_utc) > now:
                            repost_fills.append(updated_fill)
            active_checkins = await uow.checkins.list_active_for_rotation(rotation_id=updated.id)
            for checkin in active_checkins:
                if checkin.message_id is not None:
                    updated_checkin = await uow.checkins.set_message_id(
                        checkin_id=checkin.id,
                        message_id=None,
                        curr_time=now,
                    )
                    # Only treat the old message as cleared when the row was still pinged and updated.
                    if updated_checkin.status is RotationCheckinStatus.PINGED:
                        cleared_checkin_ids.append(checkin.message_id)
                        if ensure_utc_datetime(updated_checkin.deadline_at) > now:
                            repost_checkins.append(updated_checkin)

        await uow.commit()
        effects: list[RotationPostCommitEffect] = [
            PutChannelBindingEffect(binding=to_channel_binding(rotation=updated)),
        ]
        # Mirror delete_rotation so any pending debounced sticky task on the old channel is cancelled
        # even when sticky_message_id has not been persisted yet.
        if previous.status is RotationStatus.RUNNING or previous.sticky_message_id is not None:
            effects.append(
                StickyBoardEffect(
                    server_id=server_id,
                    channel_id=previous.channel_id,
                    rotation_id=previous.id,
                    remove=True,
                    sticky_message_id=previous.sticky_message_id,
                )
            )
        if updated.status is RotationStatus.RUNNING:
            effects.append(
                StickyBoardEffect(
                    server_id=server_id,
                    channel_id=updated.channel_id,
                    rotation_id=updated.id,
                    remove=False,
                )
            )
        return (
            previous,
            updated,
            True,
            tuple(dict.fromkeys(cleared_fill_ids)),
            tuple(dict.fromkeys(cleared_checkin_ids)),
            tuple(repost_fills),
            tuple(repost_checkins),
        ), tuple(effects)

    (
        (
            previous,
            updated,
            changed,
            cleared_fill_message_ids,
            cleared_checkin_message_ids,
            repost_fills,
            repost_checkins,
        ),
        effect_result,
    ) = await resolved_dispatcher.run_channel_mutation(
        server_id=server_id,
        operation=_operation,
        operation_name="rotation_v2.move_rotation_channel",
        uow_factory=uow_factory,
    )
    return MoveRotationChannelResult(
        previous=previous,
        rotation=updated,
        previous_channel_id=previous.channel_id,
        changed=changed,
        effect_result=effect_result,
        cleared_fill_message_ids=cleared_fill_message_ids,
        cleared_checkin_message_ids=cleared_checkin_message_ids,
        repost_fills=repost_fills,
        repost_checkins=repost_checkins,
    )


async def prepare_rotation_delete(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    now_utc: datetime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> RotationDeleteContext:
    """Verifies admin privileges and loads a rotation summary before delete confirmation."""
    _, normalized_alias = build_get_rotation_input(server_id=server_id, ref=rotation)
    ensure_server_admin(actor=actor, action="delete")

    async def _operation(uow: RotationUnitOfWork) -> RotationDeleteContext:
        now = resolve_utc_now(curr_time=now_utc)
        # Skip the extra rotation lookup when the caller already passed a rotation UUID.
        if rotation.rotation_id is not None:
            target_rotation_id = rotation.rotation_id
            resolved_alias = normalized_alias
        else:
            loaded = await resolve_rotation_in_uow(
                uow=uow,
                server_id=server_id,
                ref=rotation,
                lock=False,
                action="delete",
            )
            target_rotation_id = loaded.id
            resolved_alias = loaded.alias
        summary = await uow.rotations.get_summary(
            server_id=server_id,
            rotation_id=target_rotation_id,
            as_of_utc=now,
        )
        if summary is None:
            raise_rotation_not_found(ref=rotation, normalized_alias=resolved_alias, action="delete")
        return RotationDeleteContext(summary=summary)

    return await run_uow_with_retry(
        _operation,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.prepare_rotation_delete",
    )


async def delete_rotation(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    now_utc: datetime | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> DeleteRotationResult:
    """Closes active playtime sessions, deletes the rotation, and emits cache/sticky cleanup effects."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    ensure_server_admin(actor=actor, action="delete")
    resolved_dispatcher = resolve_effect_dispatcher(dispatcher=dispatcher)

    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[
        tuple[RotationRecord, tuple[RotationPlaytimeSessionRecord, ...], tuple[int, ...], tuple[int, ...]],
        tuple[RotationPostCommitEffect, ...],
    ]:
        now = resolve_utc_now(curr_time=now_utc)
        locked = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=True,
            action="delete",
        )
        # Capture active prompt message IDs before ON DELETE CASCADE removes fills and check-ins.
        deleted_fill_message_ids: tuple[int, ...] = ()
        deleted_checkin_message_ids: tuple[int, ...] = ()
        if locked.status is RotationStatus.RUNNING:
            deleted_fill_message_ids, deleted_checkin_message_ids = await collect_active_prompt_message_ids_in_uow(
                uow=uow,
                rotation_id=locked.id,
            )
        # Playtime cascade contract: close all active sessions BEFORE deleting the rotation so
        # PostgreSQL's ON DELETE SET NULL (slot_id) does not violate active_session_has_slot.
        closed_sessions = await uow.playtime.close_all_for_rotation(
            rotation_id=locked.id,
            ended_at=now,
            end_reason=RotationPlaytimeEndReason.ROTATION_STOPPED,
        )
        deleted = await uow.rotations.delete(server_id=server_id, rotation_id=locked.id)
        await uow.commit()

        effects: list[RotationPostCommitEffect] = [
            DeleteChannelBindingEffect(
                server_id=server_id,
                rotation_id=deleted.id,
                channel_id=deleted.channel_id,
            )
        ]
        if deleted.status is RotationStatus.RUNNING or deleted.sticky_message_id is not None:
            effects.append(
                StickyBoardEffect(
                    server_id=server_id,
                    channel_id=deleted.channel_id,
                    rotation_id=deleted.id,
                    remove=True,
                    sticky_message_id=deleted.sticky_message_id,
                )
            )
        return (deleted, closed_sessions, deleted_fill_message_ids, deleted_checkin_message_ids), tuple(effects)

    (
        (
            deleted,
            closed_sessions,
            deleted_fill_message_ids,
            deleted_checkin_message_ids,
        ),
        effect_result,
    ) = await resolved_dispatcher.run_channel_mutation(
        server_id=server_id,
        operation=_operation,
        operation_name="rotation_v2.delete_rotation",
        uow_factory=uow_factory,
    )
    return DeleteRotationResult(
        rotation=deleted,
        closed_sessions=closed_sessions,
        effect_result=effect_result,
        deleted_fill_message_ids=deleted_fill_message_ids,
        deleted_checkin_message_ids=deleted_checkin_message_ids,
    )
