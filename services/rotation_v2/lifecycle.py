"""Rotation v2 lifecycle service orchestration (start, stop, and channel-safety auto-stop)."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final
from uuid import UUID

from data.rotation_v2.constants import (
    RotationBlockSource,
    RotationBlockState,
    RotationFillReason,
    RotationPlaytimeEndReason,
    RotationStatus,
    RotationWakeKind,
)
from data.rotation_v2.errors import (
    RotationBlockConflictError,
    RotationExclusivityConflictKind,
    RotationPlaytimeSessionConflictError,
)
from data.rotation_v2.grid import BLOCK_STEP, floor_30m
from data.rotation_v2.protocols import RotationUnitOfWork, RotationUnitOfWorkFactory
from data.rotation_v2.types import (
    RotationPlaytimeSessionRecord,
    RotationRecord,
    RotationSlotRecord,
)
from data.rotation_v2.uow import run_uow_with_retry
from data.rotation_v2.validators import (
    DeleteBlocksFromInput,
    DeleteBlocksInput,
    RotationBlockWrite,
    SetRotationStatusInput,
    UpsertBlocksInput,
)
from services.rotation_v2.common import (
    RotationActor,
    RotationRef,
    build_get_rotation_input,
    collect_active_prompt_message_ids_in_uow,
    ensure_leader_or_admin_in_uow,
    resolve_effect_dispatcher,
    resolve_rotation_in_uow,
)
from services.rotation_v2.constants import (
    MAX_SHIFT_BLOCKS,
    MAX_SHIFT_SPAN,
    SCHEDULE_HORIZON_MIN_HOURS,
    RotationStopReason,
)
from services.rotation_v2.effects import (
    EffectDispatchResult,
    RotationEffectDispatcher,
    RotationPostCommitEffect,
    SchedulerWakeEffect,
    SetChannelBindingStatusEffect,
    StickyBoardEffect,
    merge_post_commit_effects,
)
from services.rotation_v2.eligibility import (
    MemberEligibilityResult,
    RotationEligibilityFailure,
    SchedulingCandidateLoaderProtocol,
    ServerMembershipSnapshot,
    load_member_eligibility,
    validate_membership_server,
)
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.fills import OpenedFillRequest, open_imminent_open_fills_in_uow
from services.rotation_v2.grid import (
    compute_target_horizon_end_utc,
    iter_30m_blocks,
    order_slots_with_teams,
    resolve_utc_now,
)
from services.rotation_v2.playtime import start_playtime_session_in_uow
from services.rotation_v2.policies import ensure_has_slots_to_start
from services.rotation_v2.scheduling import (
    PreloadedRotationCandidates,
    RotationPreloadInputs,
    ScheduleFillResult,
    fill_open_blocks_in_uow,
    load_preloaded_candidates,
)
from utils.validation import is_enum_member

_HORIZON_REPLENISH_DELTA: Final[timedelta] = timedelta(hours=SCHEDULE_HORIZON_MIN_HOURS)


class SkippedSeedReason(StrEnum):
    """Reasons a pre-start slot seed was skipped while starting a rotation."""

    NOT_ROSTER_MEMBER = "not_roster_member"
    INELIGIBLE = "ineligible"
    CONFLICT_OTHER_ROTATION = "conflict_other_rotation"
    DUPLICATE_USER = "duplicate_user"
    INVALID_DURATION = "invalid_duration"


@dataclass(frozen=True, slots=True)
class AcceptedSeedShift:
    """Valid pre-start seed promoted into a locked active shift on rotation start."""

    slot: RotationSlotRecord
    team_name: str
    user_id: int
    start_utc: datetime
    end_utc: datetime
    block_count: int
    session: RotationPlaytimeSessionRecord


@dataclass(frozen=True, slots=True)
class SkippedSeedWarning:
    """Warning describing a pre-start seed skipped during rotation start."""

    slot: RotationSlotRecord
    team_name: str
    user_id: int
    block_count: int | None
    reason: SkippedSeedReason
    eligibility_failures: tuple[RotationEligibilityFailure, ...] = ()
    conflict_rotation_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class StartRotationResult:
    """Outcome of starting a stopped rotation, consuming seeds, and scheduling initial blocks."""

    rotation: RotationRecord
    accepted_seeds: tuple[AcceptedSeedShift, ...]
    skipped_seeds: tuple[SkippedSeedWarning, ...]
    fill_result: ScheduleFillResult | None
    opened_fills: tuple[OpenedFillRequest, ...]
    has_imminent_open_gaps: bool
    effect_result: EffectDispatchResult


@dataclass(frozen=True, slots=True)
class StopRotationResult:
    """Outcome of manually or automatically stopping a running rotation."""

    rotation: RotationRecord
    reason: RotationStopReason
    closed_sessions: tuple[RotationPlaytimeSessionRecord, ...]
    deleted_block_count: int
    cancelled_checkin_ids: tuple[UUID, ...]
    cancelled_fill_ids: tuple[UUID, ...]
    cancelled_checkin_message_ids: tuple[int, ...]
    cancelled_fill_message_ids: tuple[int, ...]
    effect_result: EffectDispatchResult


async def _consume_seeds_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    locked_rotation: RotationRecord,
    ordered_slots: tuple[tuple[str, RotationSlotRecord], ...],
    member_ids: frozenset[int],
    current_block: datetime,
    horizon_end: datetime,
    now_utc: datetime,
    scoped_preload: PreloadedRotationCandidates | None,
    membership: ServerMembershipSnapshot | None,
    use_cache: bool,
) -> tuple[tuple[AcceptedSeedShift, ...], tuple[SkippedSeedWarning, ...], tuple[SchedulerWakeEffect, ...]]:
    """Clears all pre-start seeds and promotes valid seeds into confirmed shifts and active sessions."""
    seeded_slots = [(team_name, slot) for team_name, slot in ordered_slots if slot.seeded_user_id is not None]
    if not seeded_slots:
        return (), (), ()

    # Always clear pre-start seeds once consumed on start, even if individual seeds are skipped.
    await uow.structure.clear_all_seeds(
        server_id=server_id,
        rotation_id=locked_rotation.id,
        curr_time=now_utc,
    )

    preloaded_eligibility: Mapping[int, MemberEligibilityResult] = (
        scoped_preload.candidates.eligibility_by_user if scoped_preload is not None else {}
    )
    # Batch-load eligibility for any seeded roster member missing from preload so we avoid
    # N+1 lookups while holding the rotation FOR UPDATE lock.
    eligibility_by_user: dict[int, MemberEligibilityResult] = dict(preloaded_eligibility)
    seen_missing_check_uids: set[int] = set()
    missing_eligibility_uids: list[int] = []
    for _, slot in seeded_slots:
        uid = slot.seeded_user_id
        block_count = slot.seeded_block_count
        if (
            uid is None
            or block_count is None
            or not (1 <= block_count <= MAX_SHIFT_BLOCKS)
            or uid not in member_ids
            or uid in seen_missing_check_uids
            or uid in eligibility_by_user
        ):
            continue
        seen_missing_check_uids.add(uid)
        missing_eligibility_uids.append(uid)
    if missing_eligibility_uids:
        fetched = await load_member_eligibility(
            server_id=server_id,
            user_ids=tuple(missing_eligibility_uids),
            now_utc=now_utc,
            membership=membership,
            use_cache=use_cache,
        )
        eligibility_by_user.update(fetched)

    accepted: list[AcceptedSeedShift] = []
    skipped: list[SkippedSeedWarning] = []
    accepted_user_ids: set[int] = set()
    earliest_seed_end: datetime | None = None

    for team_name, slot in seeded_slots:
        uid = slot.seeded_user_id
        block_count = slot.seeded_block_count
        if uid is None:
            continue

        # 1. Validate seed duration within the configured 1..36 block limit.
        if block_count is None or not (1 <= block_count <= MAX_SHIFT_BLOCKS):
            skipped.append(
                SkippedSeedWarning(
                    slot=slot,
                    team_name=team_name,
                    user_id=uid,
                    block_count=block_count,
                    reason=SkippedSeedReason.INVALID_DURATION,
                )
            )
            continue

        # 2. Require active roster membership.
        if uid not in member_ids:
            skipped.append(
                SkippedSeedWarning(
                    slot=slot,
                    team_name=team_name,
                    user_id=uid,
                    block_count=block_count,
                    reason=SkippedSeedReason.NOT_ROSTER_MEMBER,
                )
            )
            continue

        # 3. Guard against duplicate users across seeded slots.
        if uid in accepted_user_ids:
            skipped.append(
                SkippedSeedWarning(
                    slot=slot,
                    team_name=team_name,
                    user_id=uid,
                    block_count=block_count,
                    reason=SkippedSeedReason.DUPLICATE_USER,
                )
            )
            continue

        # 4. Evaluate eligibility from Phase 2 preload or the batched fallback lookup above.
        eligibility = eligibility_by_user.get(uid)
        if eligibility is None or not eligibility.is_eligible:
            skipped.append(
                SkippedSeedWarning(
                    slot=slot,
                    team_name=team_name,
                    user_id=uid,
                    block_count=block_count,
                    reason=SkippedSeedReason.INELIGIBLE,
                    eligibility_failures=eligibility.failures if eligibility is not None else (),
                )
            )
            continue

        # 5. Check server-wide blocks and active playtime sessions for cross-rotation conflicts.
        seed_end = min(horizon_end, current_block + BLOCK_STEP * block_count)
        block_starts = iter_30m_blocks(start_utc=current_block, end_utc=seed_end)
        if not block_starts:
            skipped.append(
                SkippedSeedWarning(
                    slot=slot,
                    team_name=team_name,
                    user_id=uid,
                    block_count=block_count,
                    reason=SkippedSeedReason.INVALID_DURATION,
                )
            )
            continue

        existing_blocks = await uow.schedule.get_user_server_blocks(
            server_id=server_id,
            user_id=uid,
            start_utc=current_block,
            end_utc=seed_end,
        )
        if existing_blocks:
            skipped.append(
                SkippedSeedWarning(
                    slot=slot,
                    team_name=team_name,
                    user_id=uid,
                    block_count=block_count,
                    reason=SkippedSeedReason.CONFLICT_OTHER_ROTATION,
                    conflict_rotation_id=existing_blocks[0].rotation_id,
                )
            )
            continue

        active_session = await uow.playtime.get_active_for_user(server_id=server_id, user_id=uid)
        if active_session is not None:
            skipped.append(
                SkippedSeedWarning(
                    slot=slot,
                    team_name=team_name,
                    user_id=uid,
                    block_count=block_count,
                    reason=SkippedSeedReason.CONFLICT_OTHER_ROTATION,
                    conflict_rotation_id=active_session.rotation_id,
                )
            )
            continue

        # 6. Persist confirmed SEED blocks and start playtime immediately from exact start time.
        # Mark the first block as a fresh stint so a same-block stop/restart never inherits pre-stop
        # historical blocks toward the 18-hour continuous limit.
        block_writes = tuple(
            RotationBlockWrite(
                slot_id=slot.id,
                block_start_utc=block_start,
                user_id=uid,
                source=RotationBlockSource.SEED,
                state=RotationBlockState.CONFIRMED,
                starts_new_stint=(idx == 0),
            )
            for idx, block_start in enumerate(block_starts)
        )
        try:
            await uow.schedule.upsert_blocks(
                UpsertBlocksInput(
                    rotation_id=locked_rotation.id,
                    server_id=server_id,
                    blocks=block_writes,
                    curr_time=now_utc,
                )
            )
        except RotationBlockConflictError as err:
            if err.conflict_kind is not RotationExclusivityConflictKind.SERVER_USER:
                raise
            skipped.append(
                SkippedSeedWarning(
                    slot=slot,
                    team_name=team_name,
                    user_id=uid,
                    block_count=block_count,
                    reason=SkippedSeedReason.CONFLICT_OTHER_ROTATION,
                    conflict_rotation_id=err.conflict_rotation_id,
                )
            )
            continue

        try:
            session = await start_playtime_session_in_uow(
                uow=uow,
                server_id=server_id,
                rotation_id=locked_rotation.id,
                slot_id=slot.id,
                user_id=uid,
                started_at=now_utc,
                now_utc=now_utc,
            )
        except RotationPlaytimeSessionConflictError as err:
            if err.conflict_kind is not RotationExclusivityConflictKind.SERVER_USER:
                raise
            # Roll back the blocks we just wrote for this slot before skipping the seed.
            await uow.schedule.delete_blocks(
                DeleteBlocksInput(
                    rotation_id=locked_rotation.id,
                    server_id=server_id,
                    slot_id=slot.id,
                    block_starts_utc=block_starts,
                )
            )
            conflict_session = await uow.playtime.get_active_for_user(server_id=server_id, user_id=uid)
            skipped.append(
                SkippedSeedWarning(
                    slot=slot,
                    team_name=team_name,
                    user_id=uid,
                    block_count=block_count,
                    reason=SkippedSeedReason.CONFLICT_OTHER_ROTATION,
                    conflict_rotation_id=conflict_session.rotation_id if conflict_session is not None else None,
                )
            )
            continue

        accepted_user_ids.add(uid)
        accepted.append(
            AcceptedSeedShift(
                slot=slot,
                team_name=team_name,
                user_id=uid,
                start_utc=now_utc,
                end_utc=seed_end,
                block_count=len(block_starts),
                session=session,
            )
        )
        if earliest_seed_end is None or seed_end < earliest_seed_end:
            earliest_seed_end = seed_end

    wake_effects: tuple[SchedulerWakeEffect, ...] = (
        (
            SchedulerWakeEffect(
                wake_kind=RotationWakeKind.PLAYTIME_BOUNDARY,
                wake_at_utc=earliest_seed_end,
                rotation_id=locked_rotation.id,
            ),
        )
        if earliest_seed_end is not None
        else ()
    )
    return tuple(accepted), tuple(skipped), wake_effects


async def _stop_locked_rotation_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    locked: RotationRecord,
    now_utc: datetime,
) -> tuple[
    tuple[
        RotationRecord,
        tuple[RotationPlaytimeSessionRecord, ...],
        int,
        tuple[UUID, ...],
        tuple[UUID, ...],
        tuple[int, ...],
        tuple[int, ...],
    ],
    tuple[RotationPostCommitEffect, ...],
]:
    """Performs full stop cleanup inside an active locked UoW and returns stop metadata and effects."""
    previous_sticky_message_id = locked.sticky_message_id
    cancelled_fill_message_ids, cancelled_checkin_message_ids = await collect_active_prompt_message_ids_in_uow(
        uow=uow,
        rotation_id=locked.id,
    )
    closed_sessions = await uow.playtime.close_all_for_rotation(
        rotation_id=locked.id,
        ended_at=now_utc,
        end_reason=RotationPlaytimeEndReason.ROTATION_STOPPED,
    )
    deleted_block_count = await uow.schedule.delete_blocks_from(
        DeleteBlocksFromInput(
            rotation_id=locked.id,
            server_id=server_id,
            from_utc=floor_30m(ts=now_utc),
        )
    )
    cancelled_checkin_ids = await uow.checkins.cancel_all_for_rotation(
        rotation_id=locked.id,
        resolved_at=now_utc,
    )
    cancelled_fill_ids = await uow.fills.cancel_all_for_rotation(
        rotation_id=locked.id,
        curr_time=now_utc,
    )
    if previous_sticky_message_id is not None:
        locked = await uow.rotations.set_sticky_message_id(
            server_id=server_id,
            rotation_id=locked.id,
            sticky_message_id=None,
            curr_time=now_utc,
        )
    stopped = await uow.rotations.set_status(
        SetRotationStatusInput(
            rotation_id=locked.id,
            server_id=server_id,
            status=RotationStatus.STOPPED,
            curr_time=now_utc,
            horizon_end_utc=None,
            started_at=None,
        )
    )
    await uow.commit()

    effects: tuple[RotationPostCommitEffect, ...] = (
        SetChannelBindingStatusEffect(
            server_id=server_id,
            rotation_id=stopped.id,
            status=RotationStatus.STOPPED,
        ),
        StickyBoardEffect(
            server_id=server_id,
            channel_id=stopped.channel_id,
            rotation_id=stopped.id,
            remove=True,
            sticky_message_id=previous_sticky_message_id,
        ),
    )
    return (
        stopped,
        closed_sessions,
        deleted_block_count,
        cancelled_checkin_ids,
        cancelled_fill_ids,
        cancelled_checkin_message_ids,
        cancelled_fill_message_ids,
    ), effects


async def start_rotation(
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
) -> StartRotationResult:
    """Starts a stopped rotation, consumes valid seeds, schedules > 15m, and opens imminent fills."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    validate_membership_server(server_id=server_id, membership=membership)
    resolved_dispatcher = resolve_effect_dispatcher(dispatcher=dispatcher)

    # Phase 1: Authorize, verify startable state, and read roster preload inputs outside locks.
    async def _precheck(uow: RotationUnitOfWork) -> RotationPreloadInputs:
        read_now = resolve_utc_now(curr_time=now_utc)
        loaded = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=False,
            action="start",
        )
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=loaded,
            actor=actor,
            action="start",
        )
        if loaded.status is not RotationStatus.STOPPED:
            raise RotationV2ServiceError.already_running(alias=loaded.alias)
        teams = await uow.structure.list_teams(server_id=server_id, rotation_id=loaded.id)
        if not teams:
            raise RotationV2ServiceError.no_teams_configured(alias=loaded.alias)
        slot_count = await uow.structure.count_slots(rotation_id=loaded.id)
        ensure_has_slots_to_start(slot_count=slot_count, alias=loaded.alias)
        members = await uow.roster.list_all_members(rotation_id=loaded.id)
        horizon_end = compute_target_horizon_end_utc(now_utc=read_now)
        return RotationPreloadInputs(
            rotation_id=loaded.id,
            read_now=read_now,
            preload_start=floor_30m(ts=read_now),
            preload_availability_end=horizon_end + MAX_SHIFT_SPAN,
            members=members,
            roster_loaded=True,
        )

    preload_inputs = await run_uow_with_retry(
        _precheck,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.start_rotation.precheck",
    )

    # Phase 2: Project candidate availability and eligibility outside any DB lock.
    preloaded = await load_preloaded_candidates(
        server_id=server_id,
        preload_inputs=preload_inputs,
        membership=membership,
        candidate_loader=candidate_loader,
        use_cache=use_cache,
    )

    # Phase 3: Lock rotation under channel cache lock, transition status, consume seeds, and schedule.
    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[
        tuple[
            RotationRecord,
            tuple[AcceptedSeedShift, ...],
            tuple[SkippedSeedWarning, ...],
            ScheduleFillResult | None,
            tuple[OpenedFillRequest, ...],
            bool,
        ],
        tuple[RotationPostCommitEffect, ...],
    ]:
        now = resolve_utc_now(curr_time=now_utc)
        locked = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=True,
            action="start",
        )
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=locked,
            actor=actor,
            action="start",
        )
        if locked.status is not RotationStatus.STOPPED:
            raise RotationV2ServiceError.already_running(alias=locked.alias)
        teams = await uow.structure.list_teams(server_id=server_id, rotation_id=locked.id)
        if not teams:
            raise RotationV2ServiceError.no_teams_configured(alias=locked.alias)
        slots = await uow.structure.list_slots(server_id=server_id, rotation_id=locked.id)
        ensure_has_slots_to_start(slot_count=len(slots), alias=locked.alias)

        ordered_pairs = order_slots_with_teams(teams=teams, slots=slots)
        ordered_slots = tuple((team.name, slot) for team, slot in ordered_pairs)
        members = await uow.roster.list_all_members(rotation_id=locked.id)
        member_ids = frozenset(member.user_id for member in members)

        current_block = floor_30m(ts=now)
        horizon_end = compute_target_horizon_end_utc(now_utc=now)
        started = await uow.rotations.set_status(
            SetRotationStatusInput(
                rotation_id=locked.id,
                server_id=server_id,
                status=RotationStatus.RUNNING,
                curr_time=now,
                horizon_end_utc=horizon_end,
                started_at=now,
            )
        )

        scoped_preload = preloaded if preloaded is not None and preloaded.rotation_id == started.id else None
        accepted_seeds, skipped_seeds, seed_wakes = await _consume_seeds_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=started,
            ordered_slots=ordered_slots,
            member_ids=member_ids,
            current_block=current_block,
            horizon_end=horizon_end,
            now_utc=now,
            scoped_preload=scoped_preload,
            membership=membership,
            use_cache=use_cache,
        )

        preload_candidates = scoped_preload.candidates if scoped_preload is not None else None
        fill_result = await fill_open_blocks_in_uow(
            uow=uow,
            server_id=server_id,
            rotation_id=started.id,
            now_utc=now,
            extend_horizon=False,
            locked_rotation=started,
            membership=membership,
            candidate_loader=candidate_loader,
            preloaded_candidates=preload_candidates,
            use_cache=use_cache,
        )
        updated_rotation = fill_result.rotation if fill_result is not None else started

        all_slot_ids = tuple(slot.id for _, slot in ordered_pairs)
        open_fills_result = await open_imminent_open_fills_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=updated_rotation,
            slot_ids=all_slot_ids,
            reason=RotationFillReason.ROTATION_STARTED,
            now_utc=now,
            requested_by_user_id=actor.user_id,
            membership=membership,
            candidate_loader=candidate_loader,
            preloaded_candidates=preload_candidates,
            use_cache=use_cache,
        )

        # Explicitly emit HORIZON_REPLENISH because set_status already populated horizon_end_utc.
        non_channel_effects = merge_post_commit_effects(
            (
                SchedulerWakeEffect(
                    wake_kind=RotationWakeKind.HORIZON_REPLENISH,
                    wake_at_utc=horizon_end - _HORIZON_REPLENISH_DELTA,
                    rotation_id=updated_rotation.id,
                ),
            ),
            seed_wakes,
            fill_result.effects if fill_result is not None else (),
            open_fills_result.effects,
        )
        # Only display the sticky claim board when immediate/imminent openings actually exist.
        if not open_fills_result.has_imminent_open_gaps:
            non_channel_effects = tuple(
                effect for effect in non_channel_effects if not isinstance(effect, StickyBoardEffect)
            )
        effects: tuple[RotationPostCommitEffect, ...] = (
            SetChannelBindingStatusEffect(
                server_id=server_id,
                rotation_id=updated_rotation.id,
                status=RotationStatus.RUNNING,
            ),
            *non_channel_effects,
        )

        await uow.commit()
        return (
            updated_rotation,
            accepted_seeds,
            skipped_seeds,
            fill_result,
            open_fills_result.opened_fills,
            open_fills_result.has_imminent_open_gaps,
        ), effects

    (
        (
            updated_rotation,
            accepted_seeds,
            skipped_seeds,
            fill_result,
            opened_fills,
            has_imminent_open_gaps,
        ),
        effect_result,
    ) = await resolved_dispatcher.run_channel_mutation(
        server_id=server_id,
        operation=_operation,
        operation_name="rotation_v2.start_rotation",
        uow_factory=uow_factory,
    )
    return StartRotationResult(
        rotation=updated_rotation,
        accepted_seeds=accepted_seeds,
        skipped_seeds=skipped_seeds,
        fill_result=fill_result,
        opened_fills=opened_fills,
        has_imminent_open_gaps=has_imminent_open_gaps,
        effect_result=effect_result,
    )


async def stop_rotation(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    now_utc: datetime | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> StopRotationResult:
    """Manually stops a running rotation, ends playtime, clears blocks/prompts, and removes sticky board."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    resolved_dispatcher = resolve_effect_dispatcher(dispatcher=dispatcher)

    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[
        tuple[
            RotationRecord,
            tuple[RotationPlaytimeSessionRecord, ...],
            int,
            tuple[UUID, ...],
            tuple[UUID, ...],
            tuple[int, ...],
            tuple[int, ...],
        ],
        tuple[RotationPostCommitEffect, ...],
    ]:
        now = resolve_utc_now(curr_time=now_utc)
        locked = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=True,
            action="stop",
        )
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=locked,
            actor=actor,
            action="stop",
        )
        if locked.status is not RotationStatus.RUNNING:
            raise RotationV2ServiceError.already_stopped(alias=locked.alias)
        return await _stop_locked_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            locked=locked,
            now_utc=now,
        )

    (
        (
            stopped,
            closed_sessions,
            deleted_block_count,
            cancelled_checkin_ids,
            cancelled_fill_ids,
            cancelled_checkin_message_ids,
            cancelled_fill_message_ids,
        ),
        effect_result,
    ) = await resolved_dispatcher.run_channel_mutation(
        server_id=server_id,
        operation=_operation,
        operation_name="rotation_v2.stop_rotation",
        uow_factory=uow_factory,
    )
    return StopRotationResult(
        rotation=stopped,
        reason=RotationStopReason.MANUAL,
        closed_sessions=closed_sessions,
        deleted_block_count=deleted_block_count,
        cancelled_checkin_ids=cancelled_checkin_ids,
        cancelled_fill_ids=cancelled_fill_ids,
        cancelled_checkin_message_ids=cancelled_checkin_message_ids,
        cancelled_fill_message_ids=cancelled_fill_message_ids,
        effect_result=effect_result,
    )


async def auto_stop_rotation(
    *,
    server_id: int,
    rotation: RotationRef,
    reason: RotationStopReason,
    now_utc: datetime | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> StopRotationResult | None:
    """System auto-stop for unreachable/locked channels; idempotently returns `None` when stopped or absent."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    if not is_enum_member(reason, RotationStopReason) or reason is RotationStopReason.MANUAL:
        raise ValueError(f"auto_stop_rotation requires a non-manual RotationStopReason, got {reason!r}")
    resolved_dispatcher = resolve_effect_dispatcher(dispatcher=dispatcher)

    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[
        tuple[
            RotationRecord,
            tuple[RotationPlaytimeSessionRecord, ...],
            int,
            tuple[UUID, ...],
            tuple[UUID, ...],
            tuple[int, ...],
            tuple[int, ...],
        ]
        | None,
        tuple[RotationPostCommitEffect, ...],
    ]:
        now = resolve_utc_now(curr_time=now_utc)
        try:
            locked = await resolve_rotation_in_uow(
                uow=uow,
                server_id=server_id,
                ref=rotation,
                lock=True,
                action="stop",
            )
        except RotationV2ServiceError as err:
            if err.code in (RotationV2ErrorCode.ROTATION_NOT_FOUND, RotationV2ErrorCode.CHANNEL_NOT_BOUND):
                return None, ()
            raise
        if locked.status is not RotationStatus.RUNNING:
            return None, ()
        return await _stop_locked_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            locked=locked,
            now_utc=now,
        )

    payload, effect_result = await resolved_dispatcher.run_channel_mutation(
        server_id=server_id,
        operation=_operation,
        operation_name="rotation_v2.auto_stop_rotation",
        uow_factory=uow_factory,
    )
    if payload is None:
        return None
    (
        stopped,
        closed_sessions,
        deleted_block_count,
        cancelled_checkin_ids,
        cancelled_fill_ids,
        cancelled_checkin_message_ids,
        cancelled_fill_message_ids,
    ) = payload
    return StopRotationResult(
        rotation=stopped,
        reason=reason,
        closed_sessions=closed_sessions,
        deleted_block_count=deleted_block_count,
        cancelled_checkin_ids=cancelled_checkin_ids,
        cancelled_fill_ids=cancelled_fill_ids,
        cancelled_checkin_message_ids=cancelled_checkin_message_ids,
        cancelled_fill_message_ids=cancelled_fill_message_ids,
        effect_result=effect_result,
    )
