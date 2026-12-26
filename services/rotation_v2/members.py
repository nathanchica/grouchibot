"""Rotation v2 roster membership orchestration (join, add, leave, remove, and system eviction)."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from types import MappingProxyType
from uuid import UUID

from data.common.validators import ensure_utc_datetime, validate_positive_snowflake
from data.rotation_v2.constants import (
    RotationAccess,
    RotationFillReason,
    RotationPlaytimeEndReason,
    RotationStatus,
)
from data.rotation_v2.grid import BLOCK_STEP, floor_30m
from data.rotation_v2.protocols import RotationUnitOfWork, RotationUnitOfWorkFactory
from data.rotation_v2.types import (
    RotationBlockRecord,
    RotationMemberRecord,
    RotationPlaytimeSessionRecord,
    RotationRecord,
)
from data.rotation_v2.uow import run_uow_with_retry
from data.rotation_v2.validators import (
    GetBlocksInput,
    RosterUsersInput,
    SetSlotPrioritiesInput,
)
from services.rotation_v2.common import (
    RotationActor,
    RotationRef,
    build_get_rotation_input,
    ensure_leader_or_admin_in_uow,
    resolve_rotation_in_uow,
    run_uow_with_post_commit_effects,
    validate_unique_user_ids,
)
from services.rotation_v2.constants import (
    MAX_SHIFT_SPAN,
    RotationBlockVacateReason,
    RotationMemberRemoveReason,
)
from services.rotation_v2.effects import (
    EffectDispatchResult,
    NonChannelPostCommitEffect,
    RotationEffectDispatcher,
)
from services.rotation_v2.eligibility import (
    RotationEligibilityFailure,
    SchedulingCandidateLoaderProtocol,
    ServerMembershipSnapshot,
    load_member_eligibility,
    validate_membership_server,
)
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.fills import OpenedFillRequest
from services.rotation_v2.grid import resolve_utc_now
from services.rotation_v2.playtime import close_playtime_session_in_uow
from services.rotation_v2.policies import ensure_member_capacity
from services.rotation_v2.scheduling import (
    PreloadedRotationCandidates,
    RotationPreloadInputs,
    ScheduleFillResult,
    fill_open_blocks_in_uow,
    load_preloaded_candidates,
    read_preload_inputs_in_uow,
)
from services.rotation_v2.vacate import VacateBlocksSpec, vacate_blocks_in_uow
from utils.validation import is_enum_member


@dataclass(frozen=True, slots=True)
class IneligibleMemberDetail:
    """Eligibility failures reported for one candidate rejected during batch member add."""

    user_id: int
    failures: tuple[RotationEligibilityFailure, ...]


@dataclass(frozen=True, slots=True)
class JoinRotationResult:
    """Outcome of a user self-joining a rotation roster."""

    rotation: RotationRecord
    user_id: int
    primary_character_name: str | None = None
    fill_result: ScheduleFillResult | None = None
    effect_result: EffectDispatchResult | None = None


@dataclass(frozen=True, slots=True)
class AddMembersResult:
    """Outcome of a leader or admin adding one or more users to a rotation roster."""

    rotation: RotationRecord
    added_user_ids: tuple[int, ...]
    already_member_user_ids: tuple[int, ...]
    ineligible_members: tuple[IneligibleMemberDetail, ...]
    active_character_names: Mapping[int, str]
    fill_result: ScheduleFillResult | None = None
    effect_result: EffectDispatchResult | None = None

    def __post_init__(self) -> None:
        """Freezes `active_character_names` so the result DTO remains immutable."""
        object.__setattr__(self, "active_character_names", MappingProxyType(dict(self.active_character_names)))


@dataclass(frozen=True, slots=True)
class RemoveMemberResult:
    """Outcome of leaving, removing, or evicting a player from a rotation."""

    rotation: RotationRecord
    removed_user_id: int
    reason: RotationMemberRemoveReason
    self_removed: bool
    removed_from_roster: bool
    removed_priority_slot_ids: tuple[UUID, ...]
    cleared_seed_slot_ids: tuple[UUID, ...]
    vacated_blocks: tuple[RotationBlockRecord, ...]
    closed_sessions: tuple[RotationPlaytimeSessionRecord, ...]
    cancelled_checkin_ids: tuple[UUID, ...]
    cancelled_checkin_message_ids: tuple[int, ...]
    cancelled_fill_ids: tuple[UUID, ...]
    cancelled_fill_message_ids: tuple[int, ...]
    fill_result: ScheduleFillResult | None = None
    opened_fills: tuple[OpenedFillRequest, ...] = ()
    has_imminent_open_gaps: bool = False
    effect_result: EffectDispatchResult | None = None


def _synthetic_member_records(
    *,
    rotation_id: UUID,
    user_ids: Sequence[int],
    now_utc: datetime,
) -> tuple[RotationMemberRecord, ...]:
    """Builds placeholder member DTOs so Phase 2 preload includes newly joining eligible users."""
    return tuple(
        RotationMemberRecord(
            rotation_id=rotation_id,
            user_id=uid,
            joined_at=now_utc,
            sort_order=0,
        )
        for uid in user_ids
    )


async def _ensure_can_self_join_in_uow(
    *,
    uow: RotationUnitOfWork,
    rotation: RotationRecord,
    actor: RotationActor,
) -> None:
    """Allows self-join on public rotations, or for leaders/admins on private rotations."""
    if rotation.access is RotationAccess.PUBLIC or actor.is_server_admin:
        return
    leaders = await uow.roster.list_leaders(rotation_id=rotation.id)
    if any(leader.user_id == actor.user_id for leader in leaders):
        return
    raise RotationV2ServiceError.private_rotation_join(alias=rotation.alias)


def _departure_transition_reasons(
    *,
    reason: RotationMemberRemoveReason,
) -> tuple[RotationBlockVacateReason, RotationPlaytimeEndReason, RotationFillReason]:
    """Maps a member departure reason onto vacate, playtime, and fill reasons."""
    if reason is RotationMemberRemoveReason.RESTRICTED:
        return (
            RotationBlockVacateReason.RESTRICTED,
            RotationPlaytimeEndReason.RESTRICTED,
            RotationFillReason.RESTRICTED,
        )
    return (
        RotationBlockVacateReason.MEMBER_REMOVED,
        RotationPlaytimeEndReason.MEMBER_REMOVED,
        RotationFillReason.MEMBER_REMOVED,
    )


async def _run_member_departure(
    *,
    server_id: int,
    rotation: RotationRef,
    target_user_id: int,
    reason: RotationMemberRemoveReason,
    actor: RotationActor | None,
    require_leader_or_admin: bool,
    require_roster_member: bool,
    remove_roster_row: bool,
    self_removed: bool,
    requested_by_user_id: int | None,
    action: str,
    now_utc: datetime | None,
    membership: ServerMembershipSnapshot | None,
    dispatcher: RotationEffectDispatcher | None,
    uow_factory: RotationUnitOfWorkFactory | None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None,
    use_cache: bool,
    operation_name: str,
    additional_excluded_user_ids: Collection[int] = (),
    reschedule_future: bool = True,
    open_imminent_fills: bool = True,
    unsent_ping_user_ids_by_fill: Mapping[UUID, frozenset[int]] | None = None,
) -> RemoveMemberResult | None:
    """Shared 3-phase departure flow for leave, remove, guild leave, and restriction eviction."""
    vacate_reason, playtime_end_reason, fill_reason = _departure_transition_reasons(reason=reason)
    all_excluded_user_ids = frozenset({target_user_id, *additional_excluded_user_ids})

    # Phase 1: Authorize/validate upfront and gather preload inputs excluding the departing user.
    async def _precheck(uow: RotationUnitOfWork) -> RotationPreloadInputs | None:
        read_now = resolve_utc_now(curr_time=now_utc)
        try:
            loaded = await resolve_rotation_in_uow(
                uow=uow,
                server_id=server_id,
                ref=rotation,
                lock=False,
                action=action,
            )
        except RotationV2ServiceError as err:
            if not require_roster_member and err.code in (
                RotationV2ErrorCode.ROTATION_NOT_FOUND,
                RotationV2ErrorCode.CHANNEL_NOT_BOUND,
            ):
                return None
            raise

        if require_leader_or_admin:
            assert actor is not None
            await ensure_leader_or_admin_in_uow(
                uow=uow,
                rotation=loaded,
                actor=actor,
                action=action,
            )

        # Check membership via indexed lookup first so departing players with no blocks avoid
        # loading the full roster (up to 1,000 rows) or issuing a redundant get_blocks read.
        matching_membership = None
        if require_roster_member:
            memberships = await uow.roster.list_user_memberships(
                user_id=target_user_id,
                curr_time=read_now,
                server_id=server_id,
            )
            matching_membership = next(
                (ref for ref in memberships if ref.rotation_id == loaded.id and ref.is_roster_member),
                None,
            )
            if matching_membership is None:
                raise RotationV2ServiceError.user_not_in_roster(
                    user_id=target_user_id,
                    alias=loaded.alias,
                    action=action,
                )

        if loaded.status is not RotationStatus.RUNNING:
            return None

        # Skip full-roster preload when caller explicitly disabled both refills and imminent fill pings.
        if not reschedule_future and not open_imminent_fills:
            return None

        # Skip full-roster preload/projection when the departing user holds no blocks to vacate.
        # Phase 3 still cleans up roster/priorities/seeds/orphan sessions and falls back to loading
        # candidates if a block was concurrently assigned between Phase 1 and Phase 3.
        if matching_membership is not None:
            if not matching_membership.has_active_or_future_blocks:
                return None
        else:
            current_block = floor_30m(ts=read_now)
            horizon_end = (
                ensure_utc_datetime(loaded.horizon_end_utc)
                if loaded.horizon_end_utc is not None
                else current_block + BLOCK_STEP
            )
            scan_end = max(horizon_end, current_block + BLOCK_STEP) + MAX_SHIFT_SPAN
            user_blocks = await uow.schedule.get_blocks(
                GetBlocksInput(
                    rotation_id=loaded.id,
                    server_id=server_id,
                    start_utc=current_block,
                    end_utc=scan_end,
                    user_id=target_user_id,
                )
            )
            if not user_blocks:
                return None

        preload_inputs = await read_preload_inputs_in_uow(
            uow=uow,
            server_id=server_id,
            rotation=loaded,
            read_now=read_now,
            include_current_block=True,
        )
        if preload_inputs is None:
            return None
        # Exclude the departing player and any peer batch-excluded users from preload while keeping
        # roster_loaded=True so Phase 3 reconciles remaining members purely in-memory under the lock.
        filtered_members = tuple(
            member for member in preload_inputs.members if member.user_id not in all_excluded_user_ids
        )
        return replace(preload_inputs, members=filtered_members)

    preload_inputs = await run_uow_with_retry(
        _precheck,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name=f"{operation_name}.precheck",
    )

    # Phase 2: Project candidate availability outside any DB lock when running.
    preloaded = await load_preloaded_candidates(
        server_id=server_id,
        preload_inputs=preload_inputs,
        membership=membership,
        candidate_loader=candidate_loader,
        use_cache=use_cache,
    )

    # Phase 3: Lock rotation, clean up roster/priorities/seeds, vacate blocks, and re-cover gaps.
    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[RemoveMemberResult | None, tuple[NonChannelPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        try:
            locked = await resolve_rotation_in_uow(
                uow=uow,
                server_id=server_id,
                ref=rotation,
                lock=True,
                action=action,
            )
        except RotationV2ServiceError as err:
            if not require_roster_member and err.code in (
                RotationV2ErrorCode.ROTATION_NOT_FOUND,
                RotationV2ErrorCode.CHANNEL_NOT_BOUND,
            ):
                return None, ()
            raise

        if require_leader_or_admin:
            assert actor is not None
            await ensure_leader_or_admin_in_uow(
                uow=uow,
                rotation=locked,
                actor=actor,
                action=action,
            )

        slots = await uow.structure.list_slots(server_id=server_id, rotation_id=locked.id)
        priority_slots = tuple(slot for slot in slots if target_user_id in slot.priority_user_ids)
        removed_priority_slot_ids = tuple(slot.id for slot in priority_slots)

        removed_from_roster = False
        if remove_roster_row:
            removed_from_roster = await uow.roster.remove_member(
                server_id=server_id,
                rotation_id=locked.id,
                user_id=target_user_id,
            )
            if require_roster_member and not removed_from_roster:
                raise RotationV2ServiceError.user_not_in_roster(
                    user_id=target_user_id,
                    alias=locked.alias,
                    action=action,
                )
        else:
            # RESTRICTED keeps the member on the roster so unblocking can resume auto-scheduling,
            # but strips them from every slot priority pool explicitly.
            for slot in priority_slots:
                remaining_priorities = tuple(uid for uid in slot.priority_user_ids if uid != target_user_id)
                await uow.structure.set_slot_priorities(
                    SetSlotPrioritiesInput(
                        rotation_id=locked.id,
                        server_id=server_id,
                        slot_id=slot.id,
                        user_ids=remaining_priorities,
                        curr_time=now,
                    )
                )

        cleared_seed_slot_ids = await uow.structure.clear_user_seeds(
            server_id=server_id,
            rotation_id=locked.id,
            user_id=target_user_id,
            curr_time=now,
        )

        updated_rotation = locked
        vacated_blocks: tuple[RotationBlockRecord, ...] = ()
        closed_sessions: list[RotationPlaytimeSessionRecord] = []
        cancelled_checkin_ids: tuple[UUID, ...] = ()
        cancelled_checkin_message_ids: tuple[int, ...] = ()
        cancelled_fill_ids: tuple[UUID, ...] = ()
        cancelled_fill_message_ids: tuple[int, ...] = ()
        fill_result: ScheduleFillResult | None = None
        opened_fills: tuple[OpenedFillRequest, ...] = ()
        has_imminent_open_gaps = False
        effects: tuple[NonChannelPostCommitEffect, ...] = ()

        if locked.status is RotationStatus.RUNNING:
            current_block = floor_30m(ts=now)
            horizon_end = (
                ensure_utc_datetime(locked.horizon_end_utc)
                if locked.horizon_end_utc is not None
                else current_block + BLOCK_STEP
            )
            scan_end = max(horizon_end, current_block + BLOCK_STEP) + MAX_SHIFT_SPAN
            user_blocks = await uow.schedule.get_blocks(
                GetBlocksInput(
                    rotation_id=locked.id,
                    server_id=server_id,
                    start_utc=current_block,
                    end_utc=scan_end,
                    user_id=target_user_id,
                )
            )
            scoped_preload = (
                preloaded.candidates if preloaded is not None and preloaded.rotation_id == locked.id else None
            )
            if user_blocks:
                vacate_result = await vacate_blocks_in_uow(
                    uow=uow,
                    server_id=server_id,
                    locked_rotation=locked,
                    spec=VacateBlocksSpec(
                        reason=vacate_reason,
                        blocks_to_vacate=user_blocks,
                        now_utc=now,
                        opt_out_reason=None,
                        playtime_end_reason=playtime_end_reason,
                        fill_reason=fill_reason if open_imminent_fills else None,
                        requested_by_user_id=requested_by_user_id,
                        # Exclude the departing user and any peer batch-excluded users even on preload
                        # fallback (critical for RESTRICTED, whose roster row remains in place).
                        excluded_user_ids=all_excluded_user_ids,
                        unsent_ping_user_ids_by_fill=unsent_ping_user_ids_by_fill or MappingProxyType({}),
                        reschedule_future=reschedule_future,
                        open_imminent_fills=open_imminent_fills,
                    ),
                    membership=membership,
                    candidate_loader=candidate_loader,
                    preloaded_candidates=scoped_preload,
                    use_cache=use_cache,
                )
                updated_rotation = vacate_result.rotation
                vacated_blocks = vacate_result.vacated_blocks
                closed_sessions.extend(vacate_result.closed_sessions)
                cancelled_checkin_ids = vacate_result.cancelled_checkin_ids
                cancelled_checkin_message_ids = vacate_result.cancelled_checkin_message_ids
                cancelled_fill_ids = vacate_result.cancelled_fill_ids
                cancelled_fill_message_ids = vacate_result.cancelled_fill_message_ids
                fill_result = vacate_result.fill_result
                opened_fills = vacate_result.opened_fills
                has_imminent_open_gaps = vacate_result.has_imminent_open_gaps
                effects = vacate_result.effects

            # Defensive guard: close any orphaned active playtime session for this user in this rotation.
            # Skip when vacate_blocks_in_uow already closed the user's single server-wide active session.
            if not closed_sessions:
                active_session = await uow.playtime.get_active_for_user(
                    server_id=server_id,
                    user_id=target_user_id,
                )
                if active_session is not None and active_session.rotation_id == locked.id:
                    closed_orphan = await close_playtime_session_in_uow(
                        uow=uow,
                        session=active_session,
                        ended_at=now,
                        end_reason=playtime_end_reason,
                    )
                    closed_sessions.append(closed_orphan)

        did_change = bool(
            removed_from_roster
            or removed_priority_slot_ids
            or cleared_seed_slot_ids
            or vacated_blocks
            or closed_sessions
        )
        if not require_roster_member and not did_change:
            return None, ()

        if did_change:
            await uow.commit()
        return (
            RemoveMemberResult(
                rotation=updated_rotation,
                removed_user_id=target_user_id,
                reason=reason,
                self_removed=self_removed,
                removed_from_roster=removed_from_roster,
                removed_priority_slot_ids=removed_priority_slot_ids,
                cleared_seed_slot_ids=cleared_seed_slot_ids,
                vacated_blocks=vacated_blocks,
                closed_sessions=tuple(closed_sessions),
                cancelled_checkin_ids=cancelled_checkin_ids,
                cancelled_checkin_message_ids=cancelled_checkin_message_ids,
                cancelled_fill_ids=cancelled_fill_ids,
                cancelled_fill_message_ids=cancelled_fill_message_ids,
                fill_result=fill_result,
                opened_fills=opened_fills,
                has_imminent_open_gaps=has_imminent_open_gaps,
            ),
            effects,
        )

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name=operation_name,
    )
    if result is None:
        return None
    return replace(result, effect_result=effect_result)


async def join_rotation(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    now_utc: datetime | None = None,
    membership: ServerMembershipSnapshot | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> JoinRotationResult:
    """Validates access, capacity, and eligibility before self-joining a rotation roster."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    validate_membership_server(server_id=server_id, membership=membership)

    # Phase 1: Authorize, verify not already on roster, check capacity, and read preload inputs.
    async def _precheck(uow: RotationUnitOfWork) -> RotationPreloadInputs | None:
        read_now = resolve_utc_now(curr_time=now_utc)
        loaded = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=False,
            action="join",
        )
        await _ensure_can_self_join_in_uow(uow=uow, rotation=loaded, actor=actor)
        members = await uow.roster.list_all_members(rotation_id=loaded.id)
        if any(member.user_id == actor.user_id for member in members):
            raise RotationV2ServiceError.already_in_roster(user_id=actor.user_id, alias=loaded.alias)
        ensure_member_capacity(current_count=len(members), added_count=1, alias=loaded.alias)
        if loaded.status is not RotationStatus.RUNNING:
            return None
        return await read_preload_inputs_in_uow(
            uow=uow,
            server_id=server_id,
            rotation=loaded,
            read_now=read_now,
            members=members,
        )

    preload_inputs = await run_uow_with_retry(
        _precheck,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.join_rotation.precheck",
    )

    # Phase 2a: Check caller eligibility outside DB locks before preloading the full roster.
    eligibility_now = resolve_utc_now(curr_time=now_utc)
    eligibility_map = await load_member_eligibility(
        server_id=server_id,
        user_ids=(actor.user_id,),
        now_utc=eligibility_now,
        membership=membership,
        use_cache=use_cache,
    )
    user_eligibility = eligibility_map.get(actor.user_id)
    if user_eligibility is None or not user_eligibility.is_eligible:
        raise RotationV2ServiceError.member_ineligible(
            user_id=actor.user_id,
            eligibility_failures=user_eligibility.failures if user_eligibility is not None else (),
        )

    # Phase 2b: Preload roster candidates including a synthetic entry for the joining caller.
    # Skip when Phase 1 did not load the existing roster (e.g. stale horizon or no slots).
    preloaded: PreloadedRotationCandidates | None = None
    if preload_inputs is not None and preload_inputs.roster_loaded:
        augmented_members = (
            *preload_inputs.members,
            *_synthetic_member_records(
                rotation_id=preload_inputs.rotation_id,
                user_ids=(actor.user_id,),
                now_utc=preload_inputs.read_now,
            ),
        )
        preloaded = await load_preloaded_candidates(
            server_id=server_id,
            preload_inputs=replace(preload_inputs, members=augmented_members),
            membership=membership,
            candidate_loader=candidate_loader,
            use_cache=use_cache,
        )

    # Phase 3: Re-verify under FOR UPDATE lock, insert roster row, and schedule if running.
    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[JoinRotationResult, tuple[NonChannelPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        locked = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=True,
            action="join",
        )
        await _ensure_can_self_join_in_uow(uow=uow, rotation=locked, actor=actor)
        current_members = await uow.roster.list_all_members(rotation_id=locked.id)
        if any(member.user_id == actor.user_id for member in current_members):
            raise RotationV2ServiceError.already_in_roster(user_id=actor.user_id, alias=locked.alias)
        ensure_member_capacity(current_count=len(current_members), added_count=1, alias=locked.alias)

        batch = await uow.roster.add_members(
            RosterUsersInput(
                rotation_id=locked.id,
                server_id=server_id,
                user_ids=(actor.user_id,),
                curr_time=now,
            )
        )
        if not batch.changed_user_ids:
            raise RotationV2ServiceError.already_in_roster(user_id=actor.user_id, alias=locked.alias)

        updated_rotation = locked
        fill_result: ScheduleFillResult | None = None
        effects: tuple[NonChannelPostCommitEffect, ...] = ()
        if locked.status is RotationStatus.RUNNING:
            scoped_preload = (
                preloaded.candidates
                if preloaded is not None
                and preloaded.rotation_id == locked.id
                and actor.user_id in preloaded.candidates.eligibility_by_user
                else None
            )
            fill_result = await fill_open_blocks_in_uow(
                uow=uow,
                server_id=server_id,
                rotation_id=locked.id,
                now_utc=now,
                locked_rotation=locked,
                membership=membership,
                candidate_loader=candidate_loader,
                preloaded_candidates=scoped_preload,
                use_cache=use_cache,
            )
            if fill_result is not None:
                updated_rotation = fill_result.rotation
                effects = fill_result.effects

        await uow.commit()
        return (
            JoinRotationResult(
                rotation=updated_rotation,
                user_id=actor.user_id,
                primary_character_name=user_eligibility.primary_character_name,
                fill_result=fill_result,
            ),
            effects,
        )

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name="rotation_v2.join_rotation",
    )
    return replace(result, effect_result=effect_result)


async def add_members(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    user_ids: Sequence[int],
    now_utc: datetime | None = None,
    membership: ServerMembershipSnapshot | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> AddMembersResult:
    """Validates eligibility per target, adds eligible users to the roster, and schedules if running."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    validate_membership_server(server_id=server_id, membership=membership)
    deduped_ids = validate_unique_user_ids(user_ids=user_ids, field_name="user_ids", min_length=1)

    # Phase 1: Authorize caller BEFORE eligibility queries and partition already-member targets.
    async def _precheck(
        uow: RotationUnitOfWork,
    ) -> tuple[RotationRecord, tuple[int, ...], tuple[int, ...], int, RotationPreloadInputs | None]:
        read_now = resolve_utc_now(curr_time=now_utc)
        loaded = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=False,
            action="member_add",
        )
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=loaded,
            actor=actor,
            action="member_add",
        )
        existing_members = await uow.roster.list_all_members(rotation_id=loaded.id)
        existing_ids = {member.user_id for member in existing_members}
        already_member_ids = tuple(uid for uid in deduped_ids if uid in existing_ids)
        candidate_ids = tuple(uid for uid in deduped_ids if uid not in existing_ids)
        preload_inputs: RotationPreloadInputs | None = None
        if candidate_ids and loaded.status is RotationStatus.RUNNING:
            preload_inputs = await read_preload_inputs_in_uow(
                uow=uow,
                server_id=server_id,
                rotation=loaded,
                read_now=read_now,
                members=existing_members,
            )
        return loaded, already_member_ids, candidate_ids, len(existing_members), preload_inputs

    loaded_rotation, already_member_ids, candidate_ids, initial_member_count, preload_inputs = await run_uow_with_retry(
        _precheck,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.add_members.precheck",
    )
    phase1_already_ids = frozenset(already_member_ids)
    if not candidate_ids:
        return AddMembersResult(
            rotation=loaded_rotation,
            added_user_ids=(),
            already_member_user_ids=already_member_ids,
            ineligible_members=(),
            active_character_names={},
        )

    # Phase 2a: Batch-check eligibility outside DB locks only for non-member candidates.
    eligibility_now = resolve_utc_now(curr_time=now_utc)
    eligibility_map = await load_member_eligibility(
        server_id=server_id,
        user_ids=candidate_ids,
        now_utc=eligibility_now,
        membership=membership,
        use_cache=use_cache,
    )
    eligible_ids: list[int] = []
    ineligible_members: list[IneligibleMemberDetail] = []
    character_names_by_user: dict[int, str] = {}
    for uid in candidate_ids:
        check = eligibility_map.get(uid)
        if check is not None and check.is_eligible:
            eligible_ids.append(uid)
            if check.primary_character_name is not None:
                character_names_by_user[uid] = check.primary_character_name
        else:
            ineligible_members.append(
                IneligibleMemberDetail(
                    user_id=uid,
                    failures=check.failures if check is not None else (),
                )
            )

    ensure_member_capacity(
        current_count=initial_member_count,
        added_count=len(eligible_ids),
        alias=loaded_rotation.alias,
    )
    if not eligible_ids:
        return AddMembersResult(
            rotation=loaded_rotation,
            added_user_ids=(),
            already_member_user_ids=already_member_ids,
            ineligible_members=tuple(ineligible_members),
            active_character_names={},
        )

    # Phase 2b: Preload roster candidates including synthetic entries for all eligible additions.
    # Skip when Phase 1 did not load the existing roster (e.g. stale horizon or no slots).
    preloaded: PreloadedRotationCandidates | None = None
    if preload_inputs is not None and preload_inputs.roster_loaded:
        augmented_members = (
            *preload_inputs.members,
            *_synthetic_member_records(
                rotation_id=preload_inputs.rotation_id,
                user_ids=eligible_ids,
                now_utc=preload_inputs.read_now,
            ),
        )
        preloaded = await load_preloaded_candidates(
            server_id=server_id,
            preload_inputs=replace(preload_inputs, members=augmented_members),
            membership=membership,
            candidate_loader=candidate_loader,
            use_cache=use_cache,
        )

    # Phase 3: Re-verify under FOR UPDATE lock, insert eligible additions, and schedule if running.
    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[AddMembersResult, tuple[NonChannelPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        locked = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=True,
            action="member_add",
        )
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=locked,
            actor=actor,
            action="member_add",
        )
        current_members = await uow.roster.list_all_members(rotation_id=locked.id)
        current_ids = {member.user_id for member in current_members}
        # Preserve Phase 1 already-member IDs only when still targeting the same rotation ID so
        # users who leave between Phase 1 and Phase 3 stay visible without leaking across moves.
        effective_phase1_already_ids: frozenset[int] = (
            phase1_already_ids if locked.id == loaded_rotation.id else frozenset()
        )
        locked_already_ids = tuple(
            uid for uid in deduped_ids if uid in current_ids or uid in effective_phase1_already_ids
        )
        remaining_ineligible = tuple(item for item in ineligible_members if item.user_id not in current_ids)
        to_add_ids = tuple(uid for uid in eligible_ids if uid not in current_ids)
        ensure_member_capacity(
            current_count=len(current_members),
            added_count=len(to_add_ids),
            alias=locked.alias,
        )
        if not to_add_ids:
            return (
                AddMembersResult(
                    rotation=locked,
                    added_user_ids=(),
                    already_member_user_ids=locked_already_ids,
                    ineligible_members=remaining_ineligible,
                    active_character_names={},
                ),
                (),
            )

        batch = await uow.roster.add_members(
            RosterUsersInput(
                rotation_id=locked.id,
                server_id=server_id,
                user_ids=to_add_ids,
                curr_time=now,
            )
        )
        added_user_ids = batch.changed_user_ids
        updated_rotation = locked
        fill_result: ScheduleFillResult | None = None
        effects: tuple[NonChannelPostCommitEffect, ...] = ()
        if locked.status is RotationStatus.RUNNING and added_user_ids:
            scoped_preload = (
                preloaded.candidates
                if preloaded is not None
                and preloaded.rotation_id == locked.id
                and all(uid in preloaded.candidates.eligibility_by_user for uid in added_user_ids)
                else None
            )
            fill_result = await fill_open_blocks_in_uow(
                uow=uow,
                server_id=server_id,
                rotation_id=locked.id,
                now_utc=now,
                locked_rotation=locked,
                membership=membership,
                candidate_loader=candidate_loader,
                preloaded_candidates=scoped_preload,
                use_cache=use_cache,
            )
            if fill_result is not None:
                updated_rotation = fill_result.rotation
                effects = fill_result.effects

        await uow.commit()
        final_already_ids = tuple(dict.fromkeys((*locked_already_ids, *batch.skipped_user_ids)))
        added_char_names = {
            uid: character_names_by_user[uid] for uid in added_user_ids if uid in character_names_by_user
        }
        return (
            AddMembersResult(
                rotation=updated_rotation,
                added_user_ids=added_user_ids,
                already_member_user_ids=final_already_ids,
                ineligible_members=remaining_ineligible,
                active_character_names=added_char_names,
                fill_result=fill_result,
            ),
            effects,
        )

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name="rotation_v2.add_members",
    )
    return replace(result, effect_result=effect_result)


async def leave_rotation(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    now_utc: datetime | None = None,
    membership: ServerMembershipSnapshot | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> RemoveMemberResult:
    """Removes the caller from the rotation roster and vacates/re-covers any active or upcoming blocks."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    validate_membership_server(server_id=server_id, membership=membership)
    result = await _run_member_departure(
        server_id=server_id,
        rotation=rotation,
        target_user_id=actor.user_id,
        reason=RotationMemberRemoveReason.LEFT,
        actor=actor,
        require_leader_or_admin=False,
        require_roster_member=True,
        remove_roster_row=True,
        self_removed=True,
        requested_by_user_id=actor.user_id,
        action="leave",
        now_utc=now_utc,
        membership=membership,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        candidate_loader=candidate_loader,
        use_cache=use_cache,
        operation_name="rotation_v2.leave_rotation",
    )
    assert result is not None
    return result


async def remove_member(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    user_id: int,
    now_utc: datetime | None = None,
    membership: ServerMembershipSnapshot | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> RemoveMemberResult:
    """Leader/admin removal of a roster member plus cleanup and re-covering of vacated blocks."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    validate_positive_snowflake(value=user_id, field_name="user_id")
    validate_membership_server(server_id=server_id, membership=membership)
    result = await _run_member_departure(
        server_id=server_id,
        rotation=rotation,
        target_user_id=user_id,
        reason=RotationMemberRemoveReason.REMOVED,
        actor=actor,
        require_leader_or_admin=True,
        require_roster_member=True,
        remove_roster_row=True,
        self_removed=(user_id == actor.user_id),
        requested_by_user_id=actor.user_id,
        action="member_remove",
        now_utc=now_utc,
        membership=membership,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        candidate_loader=candidate_loader,
        use_cache=use_cache,
        operation_name="rotation_v2.remove_member",
    )
    assert result is not None
    return result


async def evict_member_from_rotation(
    *,
    server_id: int,
    rotation: RotationRef,
    user_id: int,
    reason: RotationMemberRemoveReason,
    additional_excluded_user_ids: Collection[int] = (),
    reschedule_future: bool = True,
    open_imminent_fills: bool = True,
    unsent_ping_user_ids_by_fill: Mapping[UUID, Collection[int]] | None = None,
    now_utc: datetime | None = None,
    membership: ServerMembershipSnapshot | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> RemoveMemberResult | None:
    """System eviction for `GUILD_LEFT` (removes roster row) or `RESTRICTED` (keeps roster row)."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    validate_positive_snowflake(value=user_id, field_name="user_id")
    validated_additional_excluded = frozenset(additional_excluded_user_ids)
    for uid in validated_additional_excluded:
        validate_positive_snowflake(value=uid, field_name="additional_excluded_user_id")
    validated_unsent_pings: dict[UUID, frozenset[int]] = {}
    if unsent_ping_user_ids_by_fill:
        for fill_id, raw_uids in unsent_ping_user_ids_by_fill.items():
            frozen_uids = frozenset(raw_uids)
            for uid in frozen_uids:
                validate_positive_snowflake(value=uid, field_name="unsent_ping_user_id")
            if frozen_uids:
                validated_unsent_pings[fill_id] = frozen_uids
    validate_membership_server(server_id=server_id, membership=membership)
    if not is_enum_member(reason, RotationMemberRemoveReason) or reason not in (
        RotationMemberRemoveReason.GUILD_LEFT,
        RotationMemberRemoveReason.RESTRICTED,
    ):
        raise ValueError(f"evict_member_from_rotation requires GUILD_LEFT or RESTRICTED, got {reason!r}")
    return await _run_member_departure(
        server_id=server_id,
        rotation=rotation,
        target_user_id=user_id,
        reason=reason,
        actor=None,
        require_leader_or_admin=False,
        require_roster_member=False,
        remove_roster_row=(reason is RotationMemberRemoveReason.GUILD_LEFT),
        self_removed=False,
        requested_by_user_id=None,
        action="member_evict",
        now_utc=now_utc,
        membership=membership,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        candidate_loader=candidate_loader,
        use_cache=use_cache,
        operation_name="rotation_v2.evict_member",
        additional_excluded_user_ids=validated_additional_excluded,
        reschedule_future=reschedule_future,
        open_imminent_fills=open_imminent_fills,
        unsent_ping_user_ids_by_fill=MappingProxyType(validated_unsent_pings),
    )
