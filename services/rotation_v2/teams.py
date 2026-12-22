"""Rotation v2 team management services (add, rename, prepare delete, delete)."""

from dataclasses import dataclass, replace
from datetime import datetime
from uuid import UUID

from data.rotation_v2.constants import RotationPlaytimeEndReason, RotationStatus
from data.rotation_v2.errors import RotationTeamNameAlreadyExistsError
from data.rotation_v2.protocols import RotationUnitOfWork, RotationUnitOfWorkFactory
from data.rotation_v2.types import (
    RotationPlaytimeSessionRecord,
    RotationRecord,
    RotationTeamRecord,
)
from data.rotation_v2.uow import run_uow_with_retry
from data.rotation_v2.validators import (
    ClosePlaytimeSessionInput,
    CreateTeamInput,
    RenameTeamInput,
)
from services.rotation_v2.common import (
    RotationActor,
    RotationRef,
    TeamRef,
    build_get_rotation_input,
    collect_active_prompt_message_ids_in_uow,
    ensure_leader_or_admin_in_uow,
    resolve_rotation_in_uow,
    resolve_team_from_list,
    run_uow_with_post_commit_effects,
    validate_team_name,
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
from services.rotation_v2.policies import ensure_not_last_slot_while_running, ensure_team_capacity
from services.rotation_v2.scheduling import (
    RotationPreloadInputs,
    ScheduleFillResult,
    load_preloaded_candidates,
    read_preload_inputs_in_uow,
    reschedule_running_rotation_in_uow,
)


@dataclass(frozen=True, slots=True)
class CreateTeamResult:
    """Outcome of creating a rotation team."""

    rotation: RotationRecord
    team: RotationTeamRecord
    effect_result: EffectDispatchResult | None = None


@dataclass(frozen=True, slots=True)
class RenameTeamResult:
    """Outcome of renaming a rotation team."""

    rotation: RotationRecord
    team: RotationTeamRecord
    previous_name: str
    changed: bool
    effect_result: EffectDispatchResult | None = None


@dataclass(frozen=True, slots=True)
class TeamDeleteContext:
    """Authorized team snapshot verified against the running last-slotted-team guard."""

    rotation: RotationRecord
    team: RotationTeamRecord
    slot_count: int


@dataclass(frozen=True, slots=True)
class DeleteTeamResult:
    """Outcome of deleting a rotation team and any active sessions on its slots."""

    rotation: RotationRecord
    deleted_team: RotationTeamRecord
    deleted_slot_count: int
    closed_sessions: tuple[RotationPlaytimeSessionRecord, ...]
    fill_result: ScheduleFillResult | None = None
    effect_result: EffectDispatchResult | None = None
    deleted_fill_message_ids: tuple[int, ...] = ()
    deleted_checkin_message_ids: tuple[int, ...] = ()


async def _authorize_and_check_team_delete_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRecord,
    team: TeamRef | str,
) -> tuple[RotationTeamRecord, set[UUID], int]:
    """Authorizes, resolves `team`, and enforces the running last-slotted-team guard."""
    await ensure_leader_or_admin_in_uow(
        uow=uow,
        rotation=rotation,
        actor=actor,
        action="team_delete",
    )
    teams = await uow.structure.list_teams(server_id=server_id, rotation_id=rotation.id)
    target = resolve_team_from_list(teams=teams, team=team, alias=rotation.alias)
    all_slots = await uow.structure.list_slots(server_id=server_id, rotation_id=rotation.id)
    team_slot_ids = {slot.id for slot in all_slots if slot.team_id == target.id}
    if team_slot_ids:
        ensure_not_last_slot_while_running(
            is_running=(rotation.status is RotationStatus.RUNNING),
            remaining_slot_count=len(all_slots) - len(team_slot_ids),
            target_kind=RotationLastSlotTargetKind.TEAM,
            alias=rotation.alias,
            team_name=target.name,
        )
    return target, team_slot_ids, len(teams)


async def _load_and_check_team_delete_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    team: TeamRef | str,
    lock: bool,
) -> tuple[RotationRecord, RotationTeamRecord, set[UUID], int]:
    """Loads a rotation, authorizes, resolves `team`, and checks the running last-slotted-team guard."""
    loaded = await resolve_rotation_in_uow(
        uow=uow,
        server_id=server_id,
        ref=rotation,
        lock=lock,
        action="team_delete",
    )
    target, team_slot_ids, team_count = await _authorize_and_check_team_delete_in_uow(
        uow=uow,
        server_id=server_id,
        actor=actor,
        rotation=loaded,
        team=team,
    )
    return loaded, target, team_slot_ids, team_count


async def add_team(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    name: str,
    now_utc: datetime | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> CreateTeamResult:
    """Adds a named team to a rotation and refreshes sticky labels when crossing 1 -> 2 teams."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    validated_name = validate_team_name(name=name)

    async def _operation(uow: RotationUnitOfWork) -> tuple[CreateTeamResult, tuple[NonChannelPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        locked = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=True,
            action="team_add",
        )
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=locked,
            actor=actor,
            action="team_add",
        )
        team_count = await uow.structure.count_teams(rotation_id=locked.id)
        ensure_team_capacity(current_count=team_count, alias=locked.alias)

        try:
            team = await uow.structure.create_team(
                CreateTeamInput(
                    rotation_id=locked.id,
                    server_id=server_id,
                    name=validated_name,
                    curr_time=now,
                )
            )
        except RotationTeamNameAlreadyExistsError as err:
            raise RotationV2ServiceError.team_already_exists(
                team_name=err.name,
                alias=locked.alias,
            ) from err

        await uow.commit()
        # Refresh the sticky board when crossing 1 -> 2 teams so options gain team prefixes.
        effects: tuple[NonChannelPostCommitEffect, ...] = (
            (
                StickyBoardEffect(
                    server_id=server_id,
                    channel_id=locked.channel_id,
                    rotation_id=locked.id,
                ),
            )
            if locked.status is RotationStatus.RUNNING and team_count == 1
            else ()
        )
        return CreateTeamResult(rotation=locked, team=team), effects

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name="rotation_v2.add_team",
    )
    return replace(result, effect_result=effect_result)


async def rename_team(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    team: TeamRef | str,
    new_name: str,
    now_utc: datetime | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> RenameTeamResult:
    """Renames a rotation team and refreshes the sticky claim board when running."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    validated_name = validate_team_name(name=new_name)

    async def _operation(uow: RotationUnitOfWork) -> tuple[RenameTeamResult, tuple[NonChannelPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        locked = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=True,
            action="team_rename",
        )
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=locked,
            actor=actor,
            action="team_rename",
        )
        teams = await uow.structure.list_teams(server_id=server_id, rotation_id=locked.id)
        target = resolve_team_from_list(teams=teams, team=team, alias=locked.alias)
        if target.name == validated_name:
            return (
                RenameTeamResult(
                    rotation=locked,
                    team=target,
                    previous_name=target.name,
                    changed=False,
                ),
                (),
            )

        try:
            updated = await uow.structure.rename_team(
                RenameTeamInput(
                    rotation_id=locked.id,
                    server_id=server_id,
                    team_id=target.id,
                    name=validated_name,
                    curr_time=now,
                )
            )
        except RotationTeamNameAlreadyExistsError as err:
            raise RotationV2ServiceError.team_already_exists(
                team_name=err.name,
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
            RenameTeamResult(
                rotation=locked,
                team=updated,
                previous_name=target.name,
                changed=(updated.name != target.name),
            ),
            effects,
        )

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name="rotation_v2.rename_team",
    )
    return replace(result, effect_result=effect_result)


async def prepare_team_delete(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    team: TeamRef | str,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> TeamDeleteContext:
    """Resolves a team and pre-checks the running last-slotted-team guard before confirmation."""
    build_get_rotation_input(server_id=server_id, ref=rotation)

    async def _operation(uow: RotationUnitOfWork) -> TeamDeleteContext:
        loaded, target, team_slot_ids, _ = await _load_and_check_team_delete_in_uow(
            uow=uow,
            server_id=server_id,
            actor=actor,
            rotation=rotation,
            team=team,
            lock=False,
        )
        return TeamDeleteContext(
            rotation=loaded,
            team=target,
            slot_count=len(team_slot_ids),
        )

    return await run_uow_with_retry(
        _operation,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.prepare_team_delete",
    )


async def delete_team(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    team: TeamRef | str,
    now_utc: datetime | None = None,
    membership: ServerMembershipSnapshot | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> DeleteTeamResult:
    """Deletes a team, closing active sessions on its slots first and rescheduling if running."""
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
            action="team_delete",
        )
        if loaded.status is not RotationStatus.RUNNING:
            return None
        _, team_slot_ids, _ = await _authorize_and_check_team_delete_in_uow(
            uow=uow,
            server_id=server_id,
            actor=actor,
            rotation=loaded,
            team=team,
        )
        if not team_slot_ids:
            return None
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
        operation_name="rotation_v2.delete_team.precheck",
    )

    # Phase 2: Project candidate availability outside any DB lock only when Phase 1 returned inputs.
    preloaded = await load_preloaded_candidates(
        server_id=server_id,
        preload_inputs=preload_inputs,
        membership=membership,
        candidate_loader=candidate_loader,
        use_cache=use_cache,
    )

    # Phase 3: Re-verify under FOR UPDATE lock, close active sessions, delete team, and reschedule.
    async def _operation(uow: RotationUnitOfWork) -> tuple[DeleteTeamResult, tuple[NonChannelPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        locked, target, team_slot_ids, team_count = await _load_and_check_team_delete_in_uow(
            uow=uow,
            server_id=server_id,
            actor=actor,
            rotation=rotation,
            team=team,
            lock=True,
        )

        # Capture active prompt message IDs on this team's slots before ON DELETE CASCADE removes them.
        deleted_fill_message_ids: tuple[int, ...] = ()
        deleted_checkin_message_ids: tuple[int, ...] = ()
        if locked.status is RotationStatus.RUNNING and team_slot_ids:
            deleted_fill_message_ids, deleted_checkin_message_ids = await collect_active_prompt_message_ids_in_uow(
                uow=uow,
                rotation_id=locked.id,
                slot_ids=team_slot_ids,
            )

        # Playtime cascade contract: close active sessions on the team's slots before deleting them.
        closed_sessions: list[RotationPlaytimeSessionRecord] = []
        if team_slot_ids:
            active_sessions = await uow.playtime.list_active_for_rotation(rotation_id=locked.id)
            for session in active_sessions:
                if session.slot_id in team_slot_ids:
                    closed = await uow.playtime.close_session(
                        ClosePlaytimeSessionInput(
                            session_id=session.id,
                            ended_at=max(now, session.started_at),
                            end_reason=RotationPlaytimeEndReason.SLOT_DELETED,
                        )
                    )
                    closed_sessions.append(closed)

        deleted_slot_count = await uow.structure.delete_team(
            server_id=server_id,
            rotation_id=locked.id,
            team_id=target.id,
        )

        updated_rotation = locked
        fill_result: ScheduleFillResult | None = None
        effects: tuple[NonChannelPostCommitEffect, ...] = ()
        if locked.status is RotationStatus.RUNNING:
            if deleted_slot_count > 0:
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
            elif team_count == 2:
                # Refresh the sticky board when deleting an empty team crosses 2 -> 1 teams.
                effects = (
                    StickyBoardEffect(
                        server_id=server_id,
                        channel_id=locked.channel_id,
                        rotation_id=locked.id,
                    ),
                )

        await uow.commit()
        return (
            DeleteTeamResult(
                rotation=updated_rotation,
                deleted_team=target,
                deleted_slot_count=deleted_slot_count,
                closed_sessions=tuple(closed_sessions),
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
        operation_name="rotation_v2.delete_team",
    )
    return replace(result, effect_result=effect_result)
