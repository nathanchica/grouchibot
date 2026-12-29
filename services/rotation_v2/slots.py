"""Rotation v2 slot and priority management services (add, rename, prepare delete, delete, priorities)."""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime

from data.rotation_v2.constants import RotationPlaytimeEndReason, RotationStatus
from data.rotation_v2.errors import (
    RotationPriorityNonMemberError,
    RotationSlotNameAlreadyExistsError,
)
from data.rotation_v2.protocols import RotationUnitOfWork, RotationUnitOfWorkFactory
from data.rotation_v2.types import (
    RotationPlaytimeSessionRecord,
    RotationRecord,
    RotationSlotRecord,
    RotationTeamRecord,
)
from data.rotation_v2.uow import run_uow_with_retry
from data.rotation_v2.validators import (
    CreateSlotInput,
    RenameSlotInput,
    SetSlotPrioritiesInput,
)
from services.rotation_v2.common import (
    RotationActor,
    RotationRef,
    SlotRef,
    TeamRef,
    build_get_rotation_input,
    collect_active_prompt_message_ids_in_uow,
    ensure_leader_or_admin_in_uow,
    resolve_rotation_in_uow,
    resolve_slot_from_lists,
    resolve_team_from_list,
    run_uow_with_post_commit_effects,
    validate_slot_name,
    validate_unique_user_ids,
)
from services.rotation_v2.effects import (
    EffectDispatchResult,
    NonChannelPostCommitEffect,
    RotationEffectDispatcher,
    StickyBoardEffect,
)
from services.rotation_v2.eligibility import (
    SchedulingCandidateLoaderProtocol,
    ServerMembershipSnapshot,
    validate_membership_server,
)
from services.rotation_v2.errors import RotationLastSlotTargetKind, RotationV2ServiceError
from services.rotation_v2.grid import resolve_utc_now
from services.rotation_v2.playtime import close_playtime_session_in_uow
from services.rotation_v2.policies import (
    ensure_not_last_slot_while_running,
    ensure_slot_capacity,
    ensure_slot_priority_capacity,
)
from services.rotation_v2.scheduling import (
    RotationPreloadInputs,
    ScheduleFillResult,
    load_preloaded_candidates,
    read_preload_inputs_in_uow,
    reschedule_running_rotation_in_uow,
)


@dataclass(frozen=True, slots=True)
class CreateSlotResult:
    """Outcome of adding a slot to a rotation team."""

    rotation: RotationRecord
    team: RotationTeamRecord
    slot: RotationSlotRecord
    fill_result: ScheduleFillResult | None = None
    effect_result: EffectDispatchResult | None = None


@dataclass(frozen=True, slots=True)
class RenameSlotResult:
    """Outcome of renaming a rotation slot."""

    rotation: RotationRecord
    team: RotationTeamRecord
    slot: RotationSlotRecord
    previous_name: str
    changed: bool
    effect_result: EffectDispatchResult | None = None


@dataclass(frozen=True, slots=True)
class SlotDeleteContext:
    """Authorized slot snapshot verified against the running last-slot guard."""

    rotation: RotationRecord
    team: RotationTeamRecord
    slot: RotationSlotRecord
    priority_count: int


@dataclass(frozen=True, slots=True)
class DeleteSlotResult:
    """Outcome of deleting a rotation slot and any active session on it."""

    rotation: RotationRecord
    team: RotationTeamRecord
    deleted_slot: RotationSlotRecord
    closed_session: RotationPlaytimeSessionRecord | None = None
    fill_result: ScheduleFillResult | None = None
    effect_result: EffectDispatchResult | None = None
    deleted_fill_message_ids: tuple[int, ...] = ()
    deleted_checkin_message_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class SlotPriorityEditorContext:
    """Authorized slot snapshot used to pre-populate the priority member editor."""

    rotation: RotationRecord
    team: RotationTeamRecord
    slot: RotationSlotRecord
    priority_user_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class UpdateSlotPrioritiesResult:
    """Outcome of replacing a slot's priority roster members."""

    rotation: RotationRecord
    team: RotationTeamRecord
    slot: RotationSlotRecord
    previous_priority_user_ids: tuple[int, ...]
    priority_user_ids: tuple[int, ...]
    changed: bool


async def _authorize_and_check_add_slot_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRecord,
    team: TeamRef | str | None,
    slot_name: str,
) -> RotationTeamRecord:
    """Authorizes, resolves the target team, and checks capacity and duplicate names upfront."""
    await ensure_leader_or_admin_in_uow(
        uow=uow,
        rotation=rotation,
        actor=actor,
        action="slot_add",
    )
    teams = await uow.structure.list_teams(server_id=server_id, rotation_id=rotation.id)
    if not teams:
        raise RotationV2ServiceError.no_teams_configured(alias=rotation.alias)
    if len(teams) == 1:
        target_team = teams[0] if team is None else resolve_team_from_list(teams=teams, team=team, alias=rotation.alias)
    elif team is None:
        raise RotationV2ServiceError.team_required_multi_team(
            alias=rotation.alias,
            available_team_names=tuple(item.name for item in teams),
        )
    else:
        target_team = resolve_team_from_list(teams=teams, team=team, alias=rotation.alias)

    team_slots = await uow.structure.list_slots(
        server_id=server_id,
        rotation_id=rotation.id,
        team_id=target_team.id,
    )
    ensure_slot_capacity(
        current_count=len(team_slots),
        team_name=target_team.name,
        alias=rotation.alias,
    )
    # Fail fast on exact or ASCII case-insensitive duplicates before preloading candidates;
    # non-ASCII locale-dependent lower() collisions are left to PostgreSQL's unique index.
    slot_name_lower = slot_name.lower()
    if any(
        existing.name == slot_name
        or (slot_name.isascii() and existing.name.isascii() and existing.name.lower() == slot_name_lower)
        for existing in team_slots
    ):
        raise RotationV2ServiceError.slot_already_exists(
            slot_name=slot_name,
            team_name=target_team.name,
            alias=rotation.alias,
        )
    return target_team


async def _load_and_check_add_slot_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    team: TeamRef | str | None,
    slot_name: str,
    lock: bool,
) -> tuple[RotationRecord, RotationTeamRecord]:
    """Loads a rotation, authorizes, resolves the target team, and checks capacity and duplicates."""
    loaded = await resolve_rotation_in_uow(
        uow=uow,
        server_id=server_id,
        ref=rotation,
        lock=lock,
        action="slot_add",
    )
    target_team = await _authorize_and_check_add_slot_in_uow(
        uow=uow,
        server_id=server_id,
        actor=actor,
        rotation=loaded,
        team=team,
        slot_name=slot_name,
    )
    return loaded, target_team


async def _authorize_and_check_slot_delete_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRecord,
    slot: SlotRef | str,
    team: TeamRef | str | None,
) -> tuple[RotationTeamRecord, RotationSlotRecord]:
    """Authorizes, resolves `(team, slot)`, and enforces the running last-slot guard."""
    await ensure_leader_or_admin_in_uow(
        uow=uow,
        rotation=rotation,
        actor=actor,
        action="slot_delete",
    )
    teams = await uow.structure.list_teams(server_id=server_id, rotation_id=rotation.id)
    all_slots = await uow.structure.list_slots(server_id=server_id, rotation_id=rotation.id)
    target_team, target_slot = resolve_slot_from_lists(
        teams=teams,
        slots=all_slots,
        slot=slot,
        team=team,
        alias=rotation.alias,
    )
    ensure_not_last_slot_while_running(
        is_running=(rotation.status is RotationStatus.RUNNING),
        remaining_slot_count=len(all_slots) - 1,
        target_kind=RotationLastSlotTargetKind.SLOT,
        alias=rotation.alias,
        team_name=target_team.name,
        slot_name=target_slot.name,
    )
    return target_team, target_slot


async def _load_and_check_slot_delete_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    slot: SlotRef | str,
    team: TeamRef | str | None,
    lock: bool,
) -> tuple[RotationRecord, RotationTeamRecord, RotationSlotRecord]:
    """Loads a rotation, authorizes, resolves `(team, slot)`, and enforces the running last-slot guard."""
    loaded = await resolve_rotation_in_uow(
        uow=uow,
        server_id=server_id,
        ref=rotation,
        lock=lock,
        action="slot_delete",
    )
    target_team, target_slot = await _authorize_and_check_slot_delete_in_uow(
        uow=uow,
        server_id=server_id,
        actor=actor,
        rotation=loaded,
        slot=slot,
        team=team,
    )
    return loaded, target_team, target_slot


async def add_slot(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    name: str,
    team: TeamRef | str | None = None,
    now_utc: datetime | None = None,
    membership: ServerMembershipSnapshot | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> CreateSlotResult:
    """Adds a slot to a rotation team and schedules open blocks when running."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    validate_membership_server(server_id=server_id, membership=membership)
    validated_name = validate_slot_name(name=name)

    # Phase 1: For running rotations, authorize, check preconditions, and read preload inputs in one UoW.
    # Stopped rotations return early so Phase 3 performs auth and creation in a single locked transaction.
    async def _precheck_and_preload_inputs(uow: RotationUnitOfWork) -> RotationPreloadInputs | None:
        loaded = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=False,
            action="slot_add",
        )
        if loaded.status is not RotationStatus.RUNNING:
            return None
        await _authorize_and_check_add_slot_in_uow(
            uow=uow,
            server_id=server_id,
            actor=actor,
            rotation=loaded,
            team=team,
            slot_name=validated_name,
        )
        return await read_preload_inputs_in_uow(
            uow=uow,
            server_id=server_id,
            rotation=loaded,
            read_now=resolve_utc_now(curr_time=now_utc),
            skip_when_no_slots=False,
        )

    preload_inputs = await run_uow_with_retry(
        _precheck_and_preload_inputs,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.add_slot.precheck",
    )

    # Phase 2: Project candidate availability outside any DB lock only when Phase 1 returned inputs.
    preloaded = await load_preloaded_candidates(
        server_id=server_id,
        preload_inputs=preload_inputs,
        membership=membership,
        candidate_loader=candidate_loader,
        use_cache=use_cache,
    )

    # Phase 3: Re-verify under FOR UPDATE lock, insert the slot, and schedule when running.
    async def _operation(uow: RotationUnitOfWork) -> tuple[CreateSlotResult, tuple[NonChannelPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        locked, target_team = await _load_and_check_add_slot_in_uow(
            uow=uow,
            server_id=server_id,
            actor=actor,
            rotation=rotation,
            team=team,
            slot_name=validated_name,
            lock=True,
        )

        try:
            created_slot = await uow.structure.create_slot(
                CreateSlotInput(
                    rotation_id=locked.id,
                    server_id=server_id,
                    team_id=target_team.id,
                    name=validated_name,
                    curr_time=now,
                )
            )
        except RotationSlotNameAlreadyExistsError as err:
            raise RotationV2ServiceError.slot_already_exists(
                slot_name=err.name,
                team_name=target_team.name,
                alias=locked.alias,
            ) from err

        updated_rotation = locked
        fill_result: ScheduleFillResult | None = None
        effects: tuple[NonChannelPostCommitEffect, ...] = ()
        if locked.status is RotationStatus.RUNNING:
            updated_rotation, fill_result, effects = await reschedule_running_rotation_in_uow(
                uow=uow,
                server_id=server_id,
                locked_rotation=locked,
                now_utc=now,
                preloaded=preloaded,
                membership=membership,
                candidate_loader=candidate_loader,
                use_cache=use_cache,
            )

        await uow.commit()
        return (
            CreateSlotResult(
                rotation=updated_rotation,
                team=target_team,
                slot=created_slot,
                fill_result=fill_result,
            ),
            effects,
        )

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name="rotation_v2.add_slot",
    )
    return replace(result, effect_result=effect_result)


async def rename_slot(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    slot: SlotRef | str,
    new_name: str,
    team: TeamRef | str | None = None,
    now_utc: datetime | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> RenameSlotResult:
    """Renames a rotation slot and refreshes the sticky claim board when running."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    validated_name = validate_slot_name(name=new_name)

    async def _operation(uow: RotationUnitOfWork) -> tuple[RenameSlotResult, tuple[NonChannelPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        locked = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=True,
            action="slot_rename",
        )
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=locked,
            actor=actor,
            action="slot_rename",
        )
        teams = await uow.structure.list_teams(server_id=server_id, rotation_id=locked.id)
        slots = await uow.structure.list_slots(server_id=server_id, rotation_id=locked.id)
        target_team, target_slot = resolve_slot_from_lists(
            teams=teams,
            slots=slots,
            slot=slot,
            team=team,
            alias=locked.alias,
        )
        if target_slot.name == validated_name:
            return (
                RenameSlotResult(
                    rotation=locked,
                    team=target_team,
                    slot=target_slot,
                    previous_name=target_slot.name,
                    changed=False,
                ),
                (),
            )

        try:
            updated = await uow.structure.rename_slot(
                RenameSlotInput(
                    rotation_id=locked.id,
                    server_id=server_id,
                    slot_id=target_slot.id,
                    name=validated_name,
                    curr_time=now,
                )
            )
        except RotationSlotNameAlreadyExistsError as err:
            raise RotationV2ServiceError.slot_already_exists(
                slot_name=err.name,
                team_name=target_team.name,
                alias=locked.alias,
            ) from err

        await uow.commit()
        effects: tuple[NonChannelPostCommitEffect, ...] = (
            (
                StickyBoardEffect(
                    server_id=server_id,
                    channel_id=locked.channel_id,
                    rotation_id=locked.id,
                ),
            )
            if locked.status is RotationStatus.RUNNING
            else ()
        )
        return (
            RenameSlotResult(
                rotation=locked,
                team=target_team,
                slot=updated,
                previous_name=target_slot.name,
                changed=(updated.name != target_slot.name),
            ),
            effects,
        )

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name="rotation_v2.rename_slot",
    )
    return replace(result, effect_result=effect_result)


async def prepare_slot_delete(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    slot: SlotRef | str,
    team: TeamRef | str | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> SlotDeleteContext:
    """Resolves a slot and pre-checks the running last-slot guard before confirmation."""
    build_get_rotation_input(server_id=server_id, ref=rotation)

    async def _operation(uow: RotationUnitOfWork) -> SlotDeleteContext:
        loaded, target_team, target_slot = await _load_and_check_slot_delete_in_uow(
            uow=uow,
            server_id=server_id,
            actor=actor,
            rotation=rotation,
            slot=slot,
            team=team,
            lock=False,
        )
        return SlotDeleteContext(
            rotation=loaded,
            team=target_team,
            slot=target_slot,
            priority_count=len(target_slot.priority_user_ids),
        )

    return await run_uow_with_retry(
        _operation,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.prepare_slot_delete",
    )


async def delete_slot(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    slot: SlotRef | str,
    team: TeamRef | str | None = None,
    now_utc: datetime | None = None,
    membership: ServerMembershipSnapshot | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> DeleteSlotResult:
    """Deletes a slot, closing its active playtime session first and rescheduling if running."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    validate_membership_server(server_id=server_id, membership=membership)

    # Phase 1: For running rotations, authorize, check preconditions, and read preload inputs in one UoW.
    # Stopped rotations return early so Phase 3 performs auth and deletion in a single locked transaction.
    async def _precheck_and_preload_inputs(uow: RotationUnitOfWork) -> RotationPreloadInputs | None:
        loaded = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=False,
            action="slot_delete",
        )
        if loaded.status is not RotationStatus.RUNNING:
            return None
        await _authorize_and_check_slot_delete_in_uow(
            uow=uow,
            server_id=server_id,
            actor=actor,
            rotation=loaded,
            slot=slot,
            team=team,
        )
        return await read_preload_inputs_in_uow(
            uow=uow,
            server_id=server_id,
            rotation=loaded,
            read_now=resolve_utc_now(curr_time=now_utc),
            skip_when_no_slots=False,
        )

    preload_inputs = await run_uow_with_retry(
        _precheck_and_preload_inputs,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.delete_slot.precheck",
    )

    # Phase 2: Project candidate availability outside any DB lock only when Phase 1 returned inputs.
    preloaded = await load_preloaded_candidates(
        server_id=server_id,
        preload_inputs=preload_inputs,
        membership=membership,
        candidate_loader=candidate_loader,
        use_cache=use_cache,
    )

    # Phase 3: Re-verify under FOR UPDATE lock, close active session, delete slot, and reschedule.
    async def _operation(uow: RotationUnitOfWork) -> tuple[DeleteSlotResult, tuple[NonChannelPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        locked, target_team, target_slot = await _load_and_check_slot_delete_in_uow(
            uow=uow,
            server_id=server_id,
            actor=actor,
            rotation=rotation,
            slot=slot,
            team=team,
            lock=True,
        )

        # Capture active prompt message IDs on this slot before ON DELETE CASCADE removes them.
        deleted_fill_message_ids: tuple[int, ...] = ()
        deleted_checkin_message_ids: tuple[int, ...] = ()
        if locked.status is RotationStatus.RUNNING:
            deleted_fill_message_ids, deleted_checkin_message_ids = await collect_active_prompt_message_ids_in_uow(
                uow=uow,
                rotation_id=locked.id,
                slot_ids=(target_slot.id,),
            )

        # Playtime cascade contract: close any active session on this slot before deleting it.
        closed_session: RotationPlaytimeSessionRecord | None = None
        active_session = await uow.playtime.get_active_for_slot(slot_id=target_slot.id)
        if active_session is not None:
            closed_session = await close_playtime_session_in_uow(
                uow=uow,
                session=active_session,
                ended_at=now,
                end_reason=RotationPlaytimeEndReason.SLOT_DELETED,
            )

        deleted_slot = await uow.structure.delete_slot(
            server_id=server_id,
            rotation_id=locked.id,
            slot_id=target_slot.id,
        )

        updated_rotation = locked
        fill_result: ScheduleFillResult | None = None
        effects: tuple[NonChannelPostCommitEffect, ...] = ()
        if locked.status is RotationStatus.RUNNING:
            updated_rotation, fill_result, effects = await reschedule_running_rotation_in_uow(
                uow=uow,
                server_id=server_id,
                locked_rotation=locked,
                now_utc=now,
                preloaded=preloaded,
                membership=membership,
                candidate_loader=candidate_loader,
                use_cache=use_cache,
            )

        await uow.commit()
        return (
            DeleteSlotResult(
                rotation=updated_rotation,
                team=target_team,
                deleted_slot=deleted_slot,
                closed_session=closed_session,
                fill_result=fill_result,
                deleted_fill_message_ids=deleted_fill_message_ids,
                deleted_checkin_message_ids=deleted_checkin_message_ids,
            ),
            effects,
        )

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name="rotation_v2.delete_slot",
    )
    return replace(result, effect_result=effect_result)


async def prepare_slot_priority_editor(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    slot: SlotRef | str,
    team: TeamRef | str | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> SlotPriorityEditorContext:
    """Loads an authorized slot and its saved priority pool for opening the priority editor."""
    build_get_rotation_input(server_id=server_id, ref=rotation)

    async def _operation(uow: RotationUnitOfWork) -> SlotPriorityEditorContext:
        loaded = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=False,
            action="slot_priority",
        )
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=loaded,
            actor=actor,
            action="slot_priority",
        )
        teams = await uow.structure.list_teams(server_id=server_id, rotation_id=loaded.id)
        slots = await uow.structure.list_slots(server_id=server_id, rotation_id=loaded.id)
        target_team, target_slot = resolve_slot_from_lists(
            teams=teams,
            slots=slots,
            slot=slot,
            team=team,
            alias=loaded.alias,
        )
        return SlotPriorityEditorContext(
            rotation=loaded,
            team=target_team,
            slot=target_slot,
            priority_user_ids=target_slot.priority_user_ids,
        )

    return await run_uow_with_retry(
        _operation,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.prepare_slot_priority_editor",
    )


async def set_slot_priorities(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    slot: SlotRef | str,
    user_ids: Sequence[int],
    team: TeamRef | str | None = None,
    now_utc: datetime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> UpdateSlotPrioritiesResult:
    """Replaces a slot's priority roster members after checking capacity and roster membership."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    deduped_ids = validate_unique_user_ids(user_ids=user_ids, field_name="user_ids")
    ensure_slot_priority_capacity(requested_count=len(deduped_ids))

    async def _operation(uow: RotationUnitOfWork) -> UpdateSlotPrioritiesResult:
        now = resolve_utc_now(curr_time=now_utc)
        locked = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=True,
            action="slot_priority",
        )
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=locked,
            actor=actor,
            action="slot_priority",
        )
        teams = await uow.structure.list_teams(server_id=server_id, rotation_id=locked.id)
        slots = await uow.structure.list_slots(server_id=server_id, rotation_id=locked.id)
        target_team, target_slot = resolve_slot_from_lists(
            teams=teams,
            slots=slots,
            slot=slot,
            team=team,
            alias=locked.alias,
        )
        previous_priorities = target_slot.priority_user_ids
        if frozenset(previous_priorities) == frozenset(deduped_ids):
            return UpdateSlotPrioritiesResult(
                rotation=locked,
                team=target_team,
                slot=target_slot,
                previous_priority_user_ids=previous_priorities,
                priority_user_ids=previous_priorities,
                changed=False,
            )
        try:
            saved_priorities = await uow.structure.set_slot_priorities(
                SetSlotPrioritiesInput(
                    rotation_id=locked.id,
                    server_id=server_id,
                    slot_id=target_slot.id,
                    user_ids=deduped_ids,
                    curr_time=now,
                )
            )
        except RotationPriorityNonMemberError as err:
            raise RotationV2ServiceError.priority_not_roster_member(
                non_member_user_ids=err.non_member_user_ids,
                alias=locked.alias,
                team_name=target_team.name,
                slot_name=target_slot.name,
            ) from err

        updated_slot = replace(
            target_slot,
            priority_user_ids=saved_priorities,
            updated_at=now,
        )
        await uow.commit()
        return UpdateSlotPrioritiesResult(
            rotation=locked,
            team=target_team,
            slot=updated_slot,
            previous_priority_user_ids=previous_priorities,
            priority_user_ids=saved_priorities,
            changed=True,
        )

    return await run_uow_with_retry(
        _operation,
        uow_factory=uow_factory,
        operation_name="rotation_v2.set_slot_priorities",
    )
