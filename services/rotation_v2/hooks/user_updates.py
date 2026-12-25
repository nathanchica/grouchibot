"""Discord-free per-user eligibility and availability hook reconciler for rotation v2."""

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Final
from uuid import UUID

from data.classicrank.validators import normalize_bounded_classicrank_name
from data.common.validators import ensure_utc_datetime, validate_positive_snowflake
from data.rotation_v2.constants import (
    RotationBlockSource,
    RotationBlockState,
    RotationCheckinStatus,
    RotationStatus,
)
from data.rotation_v2.grid import BLOCK_STEP
from data.rotation_v2.protocols import (
    RotationChannelCacheProtocol,
    RotationUnitOfWork,
    RotationUnitOfWorkFactory,
)
from data.rotation_v2.types import (
    RotationBlockRecord,
    RotationCheckinRecord,
    RotationMemberRecord,
    RotationRecord,
    UserRotationMembershipRef,
)
from data.rotation_v2.uow import run_uow_with_retry
from data.rotation_v2.validators import GetBlocksInput, GetRotationInput
from data.user_characters.queries import get_first_user_characters
from services.classicrank.actions import is_snapshot_fresh
from services.classicrank.constants import CLASSICRANK_SNAPSHOT_TTL_SECONDS
from services.classicrank.snapshots import load_cached_classicrank_characters, lookup_cached_classicrank_record
from services.classicrank.warmup import warmup_classicrank_characters
from services.rotation_v2.common import RotationRef, run_uow_with_post_commit_effects
from services.rotation_v2.constants import (
    MAX_SHIFT_SPAN,
    RotationBlockVacateReason,
    RotationMemberRemoveReason,
)
from services.rotation_v2.effects import NonChannelPostCommitEffect, RotationEffectDispatcher
from services.rotation_v2.eligibility import (
    LoadedSchedulingCandidates,
    RotationEligibilityFailure,
    SchedulingCandidateLoaderProtocol,
    ServerMembershipSnapshot,
    load_member_eligibility,
    load_scheduling_candidates,
    validate_membership_server,
)
from services.rotation_v2.grid import (
    compute_auto_schedule_start_utc,
    is_horizon_replenish_due,
    resolve_utc_now,
)
from services.rotation_v2.hooks.common import (
    build_reconcile_summary,
    rotation_sort_key,
    server_definitely_has_no_rotations,
)
from services.rotation_v2.hooks.types import (
    CharacterWarmupFn,
    MembershipSnapshotProvider,
    RotationHookReconcileSummary,
    RotationSoftReconcileResult,
)
from services.rotation_v2.members import RemoveMemberResult, evict_member_from_rotation
from services.rotation_v2.scheduling import (
    RotationPreloadInputs,
    fill_open_blocks_in_uow,
    load_preloaded_candidates,
    read_preload_inputs_in_uow,
)
from services.rotation_v2.shift_helpers import scoped_preload_candidates
from services.rotation_v2.vacate import VacateBlocksSpec, vacate_blocks_in_uow

logger = logging.getLogger(__name__)

CLASSICRANK_WARMUP_TTL: Final[timedelta] = timedelta(seconds=CLASSICRANK_SNAPSHOT_TTL_SECONDS)
_AVAILABILITY_ONLY_FAILURES: Final[frozenset[RotationEligibilityFailure]] = frozenset(
    {
        RotationEligibilityFailure.MISSING_AVAILABILITY,
        RotationEligibilityFailure.AVAILABILITY_PAUSED,
    }
)


@dataclass(frozen=True, slots=True)
class _SoftPreloadState:
    horizon_end_utc: datetime
    vacatable_blocks: tuple[RotationBlockRecord, ...]
    preload_inputs: RotationPreloadInputs | None


def _resolve_server_membership(
    *,
    server_id: int,
    membership: ServerMembershipSnapshot | None,
    membership_provider: MembershipSnapshotProvider | None,
) -> ServerMembershipSnapshot | None:
    """Returns a validated membership snapshot from either the direct argument or provider callback."""
    if membership is not None:
        validate_membership_server(server_id=server_id, membership=membership)
        return membership
    if membership_provider is None:
        return None
    provided = membership_provider(server_id)
    validate_membership_server(server_id=server_id, membership=provided)
    return provided


def _resolve_soft_vacate_reason(*, failures: tuple[RotationEligibilityFailure, ...]) -> RotationBlockVacateReason:
    """Maps soft eligibility failures onto `AVAILABILITY_CHANGED` or `ELIGIBILITY_LOST`."""
    if failures and all(failure in _AVAILABILITY_ONLY_FAILURES for failure in failures):
        return RotationBlockVacateReason.AVAILABILITY_CHANGED
    return RotationBlockVacateReason.ELIGIBILITY_LOST


def _is_unconfirmed_auto_block(block: RotationBlockRecord) -> bool:
    """Returns True for unconfirmed auto-scheduled blocks eligible for quiet freeing."""
    return block.state is RotationBlockState.UNCONFIRMED and block.source is RotationBlockSource.AUTO


def _filter_vacatable_auto_blocks(
    *,
    user_blocks: Sequence[RotationBlockRecord],
    active_checkins: Sequence[RotationCheckinRecord],
    user_id: int,
    auto_start: datetime,
) -> tuple[RotationBlockRecord, ...]:
    """Selects future unconfirmed AUTO blocks without splitting any in-flight imminent check-in."""
    # Any PINGED check-in starting before auto_start is already in flight (or awaiting expiry).
    # Skipping its full span prevents cancelling and re-pinging or resurrecting expired prompts.
    imminent_checkins = [
        checkin
        for checkin in active_checkins
        if checkin.status is RotationCheckinStatus.PINGED
        and checkin.user_id == user_id
        and ensure_utc_datetime(checkin.shift_start_utc) < auto_start
    ]
    vacatable: list[RotationBlockRecord] = []
    for block in user_blocks:
        if not _is_unconfirmed_auto_block(block):
            continue
        block_start = ensure_utc_datetime(block.block_start_utc)
        if block_start < auto_start:
            continue
        overlaps_imminent_checkin = any(
            block.slot_id == checkin.slot_id
            and ensure_utc_datetime(checkin.shift_start_utc) <= block_start < ensure_utc_datetime(checkin.shift_end_utc)
            for checkin in imminent_checkins
        )
        if not overlaps_imminent_checkin:
            vacatable.append(block)
    return tuple(vacatable)


async def _load_vacatable_auto_blocks_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    rotation: RotationRecord,
    user_id: int,
    auto_start: datetime,
) -> tuple[RotationBlockRecord, ...]:
    """Loads future unconfirmed AUTO blocks for `user_id` without splitting an active imminent check-in."""
    if rotation.horizon_end_utc is None:
        return ()
    scan_end = max(ensure_utc_datetime(rotation.horizon_end_utc), auto_start) + MAX_SHIFT_SPAN
    user_blocks = await uow.schedule.get_blocks(
        GetBlocksInput(
            rotation_id=rotation.id,
            server_id=server_id,
            start_utc=auto_start,
            end_utc=scan_end,
            user_id=user_id,
        )
    )
    if not any(_is_unconfirmed_auto_block(block) for block in user_blocks):
        return ()
    active_checkins = await uow.checkins.list_active_for_rotation(rotation_id=rotation.id)
    return _filter_vacatable_auto_blocks(
        user_blocks=user_blocks,
        active_checkins=active_checkins,
        user_id=user_id,
        auto_start=auto_start,
    )


async def _warmup_user_first_character_if_needed(*, user_id: int, curr_time: datetime) -> None:
    """Best-effort refreshes a roster member's oldest character ClassicRank snapshot outside locks."""
    first_chars = await get_first_user_characters(user_ids=(user_id,))
    first_char = first_chars.get(user_id)
    if first_char is None:
        return
    bounded_name = normalize_bounded_classicrank_name(name=first_char.name)
    if bounded_name is None:
        return

    cached_by_key = await load_cached_classicrank_characters(
        character_names=(bounded_name,),
        log_context=f"rotation v2 user hook warmup for user {user_id}",
    )
    cached_record = lookup_cached_classicrank_record(
        records_by_key=cached_by_key,
        character_name=bounded_name,
    )
    if cached_record is not None and is_snapshot_fresh(
        fetched_at=cached_record.fetched_at,
        curr_time=curr_time,
        ttl=CLASSICRANK_WARMUP_TTL,
    ):
        return

    await warmup_classicrank_characters(
        character_names=(bounded_name,),
        curr_time=curr_time,
        log_context=f"rotation v2 user hook user_id={user_id}, character={bounded_name!r}",
    )


async def _run_best_effort_character_warmup(
    *,
    user_id: int,
    now_utc: datetime,
    character_warmup_fn: CharacterWarmupFn | None,
) -> None:
    """Runs ClassicRank warmup outside locks while isolating non-cancellation failures."""
    try:
        if character_warmup_fn is not None:
            await character_warmup_fn(user_id, now_utc)
        else:
            await _warmup_user_first_character_if_needed(user_id=user_id, curr_time=now_utc)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.debug("Ignored rotation v2 ClassicRank warmup failure for user %s", user_id, exc_info=True)


async def _reconcile_soft_ineligibility_for_rotation(
    *,
    server_id: int,
    rotation_id: UUID,
    user_id: int,
    vacate_reason: RotationBlockVacateReason,
    now_utc: datetime,
    membership: ServerMembershipSnapshot | None,
    dispatcher: RotationEffectDispatcher | None,
    uow_factory: RotationUnitOfWorkFactory | None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None,
    use_cache: bool,
    reschedule_future: bool = True,
    trim_to_uncovered_only: bool = False,
) -> RotationSoftReconcileResult | None:
    """Quietly frees future (`>= auto_start`) unconfirmed AUTO blocks (all, or only uncovered ones)."""
    auto_start = compute_auto_schedule_start_utc(now_utc=now_utc)

    # Phase 1: Skip preload and row locking when the user holds no future unconfirmed AUTO blocks.
    async def _preload_read(uow: RotationUnitOfWork) -> _SoftPreloadState | None:
        loaded = await uow.rotations.get(GetRotationInput(server_id=server_id, rotation_id=rotation_id))
        if loaded is None or loaded.status is not RotationStatus.RUNNING or loaded.horizon_end_utc is None:
            return None
        vacatable = await _load_vacatable_auto_blocks_in_uow(
            uow=uow,
            server_id=server_id,
            rotation=loaded,
            user_id=user_id,
            auto_start=auto_start,
        )
        if not vacatable:
            return None
        horizon_end = ensure_utc_datetime(loaded.horizon_end_utc)
        if not reschedule_future:
            return _SoftPreloadState(
                horizon_end_utc=horizon_end,
                vacatable_blocks=vacatable,
                preload_inputs=None,
            )
        preload_inputs = await read_preload_inputs_in_uow(
            uow=uow,
            server_id=server_id,
            rotation=loaded,
            read_now=now_utc,
            include_current_block=False,
        )
        if preload_inputs is None:
            return None
        # Exclude the target user from preload while keeping roster_loaded=True so Phase 3
        # refills teammates without ever assigning blocks back to this user.
        filtered_members = tuple(member for member in preload_inputs.members if member.user_id != user_id)
        return _SoftPreloadState(
            horizon_end_utc=horizon_end,
            vacatable_blocks=vacatable,
            preload_inputs=replace(preload_inputs, members=filtered_members),
        )

    preload_state = await run_uow_with_retry(
        _preload_read,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.hooks.soft_ineligible.preload",
    )
    if preload_state is None:
        return None

    # Phase 2: When trimming only uncovered blocks for an unverified user, check their own
    # availability with membership=None first so blocked-role skipping does not zero out their
    # covered blocks, and skip teammate preload/locking if every block is still covered.
    preloaded_covered_blocks: frozenset[datetime] | None = None
    preloaded_max_end: datetime | None = None
    if trim_to_uncovered_only:
        preloaded_max_end = max(
            ensure_utc_datetime(block.block_start_utc) + BLOCK_STEP for block in preload_state.vacatable_blocks
        )
        preloaded_covered_blocks = await _resolve_user_covered_blocks(
            server_id=server_id,
            rotation_id=rotation_id,
            user_id=user_id,
            auto_start=auto_start,
            horizon_end=preload_state.horizon_end_utc,
            max_block_end=preloaded_max_end,
            now_utc=now_utc,
            scoped_preload=None,
            membership=None,
            candidate_loader=candidate_loader,
            use_cache=use_cache,
        )
        if all(
            ensure_utc_datetime(block.block_start_utc) in preloaded_covered_blocks
            for block in preload_state.vacatable_blocks
        ):
            return None

    # Project remaining candidate availability outside any DB lock when rescheduling.
    preloaded = (
        await load_preloaded_candidates(
            server_id=server_id,
            preload_inputs=preload_state.preload_inputs,
            membership=membership,
            candidate_loader=candidate_loader,
            use_cache=use_cache,
        )
        if preload_state.preload_inputs is not None
        else None
    )

    # Phase 3: Lock the rotation, re-read authoritative future unconfirmed AUTO blocks, and vacate quietly.
    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[RotationSoftReconcileResult | None, tuple[NonChannelPostCommitEffect, ...]]:
        locked = await uow.rotations.lock_for_update(server_id=server_id, rotation_id=rotation_id)
        if locked is None or locked.status is not RotationStatus.RUNNING or locked.horizon_end_utc is None:
            return None, ()
        locked_auto_start = compute_auto_schedule_start_utc(now_utc=now_utc)
        auto_unconfirmed = await _load_vacatable_auto_blocks_in_uow(
            uow=uow,
            server_id=server_id,
            rotation=locked,
            user_id=user_id,
            auto_start=locked_auto_start,
        )
        if not auto_unconfirmed:
            return None, ()

        if trim_to_uncovered_only:
            locked_max_end = max(ensure_utc_datetime(block.block_start_utc) + BLOCK_STEP for block in auto_unconfirmed)
            if (
                preloaded_covered_blocks is not None
                and preloaded_max_end is not None
                and locked_auto_start == auto_start
                and locked_max_end <= preloaded_max_end
            ):
                covered_blocks = preloaded_covered_blocks
            else:
                covered_blocks = await _resolve_user_covered_blocks(
                    server_id=server_id,
                    rotation_id=locked.id,
                    user_id=user_id,
                    auto_start=locked_auto_start,
                    horizon_end=ensure_utc_datetime(locked.horizon_end_utc),
                    max_block_end=locked_max_end,
                    now_utc=now_utc,
                    scoped_preload=None,
                    membership=None,
                    candidate_loader=candidate_loader,
                    use_cache=use_cache,
                )
            blocks_to_vacate = tuple(
                block for block in auto_unconfirmed if ensure_utc_datetime(block.block_start_utc) not in covered_blocks
            )
            if not blocks_to_vacate:
                return None, ()
        else:
            blocks_to_vacate = auto_unconfirmed

        vacate_result = await vacate_blocks_in_uow(
            uow=uow,
            server_id=server_id,
            locked_rotation=locked,
            spec=VacateBlocksSpec(
                reason=vacate_reason,
                blocks_to_vacate=blocks_to_vacate,
                now_utc=now_utc,
                opt_out_reason=None,
                playtime_end_reason=None,
                fill_reason=None,
                excluded_user_ids=frozenset({user_id}),
                reschedule_future=reschedule_future,
                open_imminent_fills=False,
            ),
            membership=membership,
            candidate_loader=candidate_loader,
            preloaded_candidates=scoped_preload_candidates(preloaded=preloaded, rotation_id=locked.id),
            use_cache=use_cache,
        )
        await uow.commit()
        return (
            RotationSoftReconcileResult(
                rotation=vacate_result.rotation,
                user_id=user_id,
                vacate_reason=vacate_reason,
                vacated_blocks=vacate_result.vacated_blocks,
                cancelled_checkin_ids=vacate_result.cancelled_checkin_ids,
                cancelled_checkin_message_ids=vacate_result.cancelled_checkin_message_ids,
                fill_result=vacate_result.fill_result,
            ),
            vacate_result.effects,
        )

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name="rotation_v2.hooks.soft_ineligible",
    )
    if result is None:
        return None
    return replace(result, effect_result=effect_result)


async def _resolve_user_covered_blocks(
    *,
    server_id: int,
    rotation_id: UUID,
    user_id: int,
    auto_start: datetime,
    horizon_end: datetime,
    max_block_end: datetime,
    now_utc: datetime,
    scoped_preload: LoadedSchedulingCandidates | None,
    membership: ServerMembershipSnapshot | None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None,
    use_cache: bool,
) -> frozenset[datetime]:
    """Resolves `user_id`'s covered future blocks from preload or a targeted fallback reload."""
    if (
        scoped_preload is not None
        and scoped_preload.covers_window(
            window_start_utc=auto_start,
            availability_end_utc=max_block_end,
        )
        and user_id in scoped_preload.eligibility_by_user
    ):
        matched = next((cand for cand in scoped_preload.candidates if cand.user_id == user_id), None)
        return matched.available_blocks if matched is not None else frozenset()

    # Fallback path: preload missed the user (e.g. concurrent join) or did not cover the required span.
    loader = candidate_loader if candidate_loader is not None else load_scheduling_candidates
    reloaded = await loader(
        server_id=server_id,
        members=(
            RotationMemberRecord(
                rotation_id=rotation_id,
                user_id=user_id,
                joined_at=now_utc,
                sort_order=0,
            ),
        ),
        opt_outs=(),
        window_start_utc=auto_start,
        availability_end_utc=max(horizon_end, max_block_end) + MAX_SHIFT_SPAN,
        now_utc=now_utc,
        membership=membership,
        use_cache=use_cache,
    )
    matched = next((cand for cand in reloaded.candidates if cand.user_id == user_id), None)
    return matched.available_blocks if matched is not None else frozenset()


async def _reconcile_eligible_user_for_rotation(
    *,
    server_id: int,
    rotation_id: UUID,
    user_id: int,
    is_roster_member: bool,
    has_active_or_future_blocks: bool,
    now_utc: datetime,
    membership: ServerMembershipSnapshot | None,
    dispatcher: RotationEffectDispatcher | None,
    uow_factory: RotationUnitOfWorkFactory | None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None,
    use_cache: bool,
) -> RotationSoftReconcileResult | None:
    """Frees uncovered future unconfirmed AUTO blocks and refills open future blocks for an eligible user."""
    preload_auto_start = compute_auto_schedule_start_utc(now_utc=now_utc)

    # Phase 1: Read rotation and preload inputs outside any FOR UPDATE lock.
    async def _preload_read(uow: RotationUnitOfWork) -> RotationPreloadInputs | None:
        loaded = await uow.rotations.get(GetRotationInput(server_id=server_id, rotation_id=rotation_id))
        if loaded is None or loaded.status is not RotationStatus.RUNNING or loaded.horizon_end_utc is None:
            return None
        # Non-roster holders cannot be auto-scheduled into open blocks; skip full-roster preload
        # and row locking completely when they hold no vacatable future unconfirmed AUTO blocks.
        if not is_roster_member:
            vacatable = await _load_vacatable_auto_blocks_in_uow(
                uow=uow,
                server_id=server_id,
                rotation=loaded,
                user_id=user_id,
                auto_start=preload_auto_start,
            )
            if not vacatable:
                return None
        preload_inputs = await read_preload_inputs_in_uow(
            uow=uow,
            server_id=server_id,
            rotation=loaded,
            read_now=now_utc,
            include_current_block=False,
        )
        if preload_inputs is None:
            return None
        user_in_roster = any(member.user_id == user_id for member in preload_inputs.members)
        if preload_inputs.roster_loaded and not user_in_roster and not has_active_or_future_blocks:
            return None
        return preload_inputs

    preload_inputs = await run_uow_with_retry(
        _preload_read,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.hooks.eligible.preload",
    )
    if preload_inputs is None:
        return None

    # Phase 2: Project candidate availability outside any DB lock.
    preloaded = await load_preloaded_candidates(
        server_id=server_id,
        preload_inputs=preload_inputs,
        membership=membership,
        candidate_loader=candidate_loader,
        use_cache=use_cache,
    )

    # Phase 3: Lock the rotation, free uncovered unconfirmed AUTO blocks, and refill open future blocks.
    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[RotationSoftReconcileResult | None, tuple[NonChannelPostCommitEffect, ...]]:
        locked = await uow.rotations.lock_for_update(server_id=server_id, rotation_id=rotation_id)
        if locked is None or locked.status is not RotationStatus.RUNNING or locked.horizon_end_utc is None:
            return None, ()

        auto_start = compute_auto_schedule_start_utc(now_utc=now_utc)
        horizon_end = ensure_utc_datetime(locked.horizon_end_utc)
        auto_unconfirmed = await _load_vacatable_auto_blocks_in_uow(
            uow=uow,
            server_id=server_id,
            rotation=locked,
            user_id=user_id,
            auto_start=auto_start,
        )
        scoped_preload = scoped_preload_candidates(preloaded=preloaded, rotation_id=locked.id)
        # For roster members, drop stale preloads that omitted user_id (e.g. concurrent join) so
        # downstream refills reload with user_id included. For non-roster holders, keep scoped_preload
        # intact so vacating their blocks never forces a full-roster reload inside the FOR UPDATE lock.
        if is_roster_member:
            fill_preload = (
                scoped_preload
                if (scoped_preload is not None and user_id in scoped_preload.eligibility_by_user)
                else None
            )
        else:
            fill_preload = scoped_preload

        if auto_unconfirmed:
            max_block_end = max(ensure_utc_datetime(block.block_start_utc) + BLOCK_STEP for block in auto_unconfirmed)
            covered_blocks = await _resolve_user_covered_blocks(
                server_id=server_id,
                rotation_id=locked.id,
                user_id=user_id,
                auto_start=auto_start,
                horizon_end=horizon_end,
                max_block_end=max_block_end,
                now_utc=now_utc,
                scoped_preload=scoped_preload,
                membership=membership,
                candidate_loader=candidate_loader,
                use_cache=use_cache,
            )
            uncovered_auto_blocks = tuple(
                block for block in auto_unconfirmed if ensure_utc_datetime(block.block_start_utc) not in covered_blocks
            )
            if uncovered_auto_blocks:
                vacate_result = await vacate_blocks_in_uow(
                    uow=uow,
                    server_id=server_id,
                    locked_rotation=locked,
                    spec=VacateBlocksSpec(
                        reason=RotationBlockVacateReason.AVAILABILITY_CHANGED,
                        blocks_to_vacate=uncovered_auto_blocks,
                        now_utc=now_utc,
                        opt_out_reason=None,
                        playtime_end_reason=None,
                        fill_reason=None,
                        reschedule_future=True,
                        open_imminent_fills=False,
                    ),
                    membership=membership,
                    candidate_loader=candidate_loader,
                    preloaded_candidates=fill_preload,
                    use_cache=use_cache,
                )
                await uow.commit()
                return (
                    RotationSoftReconcileResult(
                        rotation=vacate_result.rotation,
                        user_id=user_id,
                        vacate_reason=RotationBlockVacateReason.AVAILABILITY_CHANGED,
                        vacated_blocks=vacate_result.vacated_blocks,
                        cancelled_checkin_ids=vacate_result.cancelled_checkin_ids,
                        cancelled_checkin_message_ids=vacate_result.cancelled_checkin_message_ids,
                        fill_result=vacate_result.fill_result,
                    ),
                    vacate_result.effects,
                )

        # Non-roster holders cannot be auto-scheduled into open future blocks, so stop here
        # rather than running fill_open_blocks_in_uow under the lock.
        if not is_roster_member:
            return None, ()

        # Fast-exit when the preload window covers [auto_start, horizon_end), the user has no
        # available blocks in it, and no horizon replenish is due.
        if (
            scoped_preload is not None
            and horizon_end > auto_start
            and scoped_preload.covers_window(
                window_start_utc=auto_start,
                availability_end_utc=horizon_end,
            )
            and user_id in scoped_preload.eligibility_by_user
            and not any(cand.user_id == user_id for cand in scoped_preload.candidates)
            and not is_horizon_replenish_due(horizon_end_utc=locked.horizon_end_utc, now_utc=now_utc)
        ):
            return None, ()

        fill_result = await fill_open_blocks_in_uow(
            uow=uow,
            server_id=server_id,
            rotation_id=locked.id,
            now_utc=now_utc,
            locked_rotation=locked,
            membership=membership,
            candidate_loader=candidate_loader,
            preloaded_candidates=fill_preload,
            use_cache=use_cache,
        )
        if fill_result is not None and (fill_result.written_blocks or fill_result.horizon_extended):
            await uow.commit()
            return (
                RotationSoftReconcileResult(
                    rotation=fill_result.rotation,
                    user_id=user_id,
                    fill_result=fill_result,
                ),
                fill_result.effects,
            )
        return (
            RotationSoftReconcileResult(
                rotation=locked,
                user_id=user_id,
                fill_result=fill_result,
            ),
            (),
        )

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name="rotation_v2.hooks.eligible",
    )
    if result is None:
        return None
    return replace(result, effect_result=effect_result)


async def reconcile_user_update(
    *,
    user_id: int,
    server_id: int | None = None,
    now_utc: datetime | None = None,
    membership: ServerMembershipSnapshot | None = None,
    membership_provider: MembershipSnapshotProvider | None = None,
    channel_cache: RotationChannelCacheProtocol | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    character_warmup_fn: CharacterWarmupFn | None = None,
    enable_classicrank_warmup: bool = True,
    use_cache: bool = True,
) -> RotationHookReconcileSummary:
    """Reconciles a user's eligibility, availability, or restriction change across affected rotations."""
    validate_positive_snowflake(value=user_id, field_name="user_id")
    if server_id is not None:
        validate_positive_snowflake(value=server_id, field_name="server_id")
        validate_membership_server(server_id=server_id, membership=membership)
    elif membership is not None:
        raise ValueError(
            "membership cannot be provided without server_id; use membership_provider for cross-server reconciliation"
        )

    now = resolve_utc_now(curr_time=now_utc)
    if server_id is not None and server_definitely_has_no_rotations(
        server_id=server_id,
        channel_cache=channel_cache,
        running_only=False,
    ):
        return RotationHookReconcileSummary()

    # Phase 1: Discover rotations where this user is a roster member or holds active/future blocks.
    memberships = await run_uow_with_retry(
        lambda uow: uow.roster.list_user_memberships(
            user_id=user_id,
            curr_time=now,
            server_id=server_id,
        ),
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.hooks.reconcile_user_update.memberships",
    )
    if not memberships:
        return RotationHookReconcileSummary()

    # Phase 2: Warm the user's oldest character ClassicRank snapshot outside all locks.
    if enable_classicrank_warmup and any(ref.is_roster_member for ref in memberships):
        await _run_best_effort_character_warmup(
            user_id=user_id,
            now_utc=now,
            character_warmup_fn=character_warmup_fn,
        )

    refs_by_server: dict[int, list[UserRotationMembershipRef]] = {}
    for ref in memberships:
        refs_by_server.setdefault(ref.server_id, []).append(ref)

    recomputed_rotation_ids: list[UUID] = []
    changed_rotation_ids: list[UUID] = []
    evictions: list[RemoveMemberResult] = []
    soft_reconciles: list[RotationSoftReconcileResult] = []
    failed_server_ids: list[int] = []
    isolate_server_errors = server_id is None and len(refs_by_server) > 1

    # Phase 3: Evaluate eligibility and reconcile each server's rotations in deterministic start order.
    for target_server_id, server_refs in sorted(refs_by_server.items()):
        ordered_refs = sorted(
            server_refs,
            key=lambda ref: rotation_sort_key(started_at=ref.started_at, rotation_id=ref.rotation_id),
        )
        try:
            server_membership = _resolve_server_membership(
                server_id=target_server_id,
                membership=membership,
                membership_provider=membership_provider,
            )
            eligibility_map = await load_member_eligibility(
                server_id=target_server_id,
                user_ids=(user_id,),
                now_utc=now,
                membership=server_membership,
                use_cache=use_cache,
            )
            eligibility = eligibility_map[user_id]
            # Evaluate DB-verified hard restrictions (NOT_IN_SERVER, TIMED_OUT, BLOCKED_ROLE)
            # before checking blocked_role_check_skipped so timed-out users are still evicted even
            # when the Discord membership snapshot is missing.
            if RotationEligibilityFailure.NOT_IN_SERVER in eligibility.failures:
                evict_reason = RotationMemberRemoveReason.GUILD_LEFT
            elif (
                RotationEligibilityFailure.TIMED_OUT in eligibility.failures
                or RotationEligibilityFailure.BLOCKED_ROLE in eligibility.failures
            ):
                evict_reason = RotationMemberRemoveReason.RESTRICTED
            else:
                evict_reason = None

            # When blocked roles are configured and membership is missing altogether, evictions and
            # soft vacations still proceed safely, while teammate refills and fill pings are skipped.
            can_refill_safely = not (eligibility.blocked_role_check_skipped and server_membership is None)

            if evict_reason is not None:
                if not can_refill_safely:
                    logger.warning(
                        "Skipping rotation refills and fill pings while evicting user %s in server %s: "
                        "blocked roles are configured but no membership snapshot was provided",
                        user_id,
                        target_server_id,
                    )
                for ref in ordered_refs:
                    eviction = await evict_member_from_rotation(
                        server_id=target_server_id,
                        rotation=RotationRef.by_id(ref.rotation_id),
                        user_id=user_id,
                        reason=evict_reason,
                        reschedule_future=can_refill_safely,
                        open_imminent_fills=can_refill_safely,
                        now_utc=now,
                        membership=server_membership,
                        dispatcher=dispatcher,
                        uow_factory=uow_factory,
                        candidate_loader=candidate_loader,
                        use_cache=use_cache,
                    )
                    if eviction is not None:
                        evictions.append(eviction)
                        recomputed_rotation_ids.append(ref.rotation_id)
                        changed_rotation_ids.append(ref.rotation_id)
            elif eligibility.has_soft_failure:
                if not can_refill_safely:
                    logger.warning(
                        "Skipping rotation refills while vacating soft-ineligible blocks for user %s in server %s: "
                        "blocked roles are configured but no membership snapshot was provided",
                        user_id,
                        target_server_id,
                    )
                vacate_reason = _resolve_soft_vacate_reason(failures=eligibility.failures)
                for ref in ordered_refs:
                    if ref.status is not RotationStatus.RUNNING or not ref.has_active_or_future_blocks:
                        continue
                    soft_result = await _reconcile_soft_ineligibility_for_rotation(
                        server_id=target_server_id,
                        rotation_id=ref.rotation_id,
                        user_id=user_id,
                        vacate_reason=vacate_reason,
                        now_utc=now,
                        membership=server_membership,
                        dispatcher=dispatcher,
                        uow_factory=uow_factory,
                        candidate_loader=candidate_loader,
                        use_cache=use_cache,
                        reschedule_future=can_refill_safely,
                    )
                    if soft_result is not None:
                        soft_reconciles.append(soft_result)
                        recomputed_rotation_ids.append(ref.rotation_id)
                        if soft_result.has_changes:
                            changed_rotation_ids.append(ref.rotation_id)
            elif eligibility.blocked_role_check_skipped:
                # Skip new-block fills for this user when their blocked roles could not be verified
                # (either no membership snapshot or an incomplete snapshot omitting user_id), while
                # still quietly freeing any uncovered future unconfirmed AUTO blocks.
                logger.warning(
                    "Skipping eligible fills for user %s in server %s: "
                    "blocked roles are configured but this user's roles could not be verified",
                    user_id,
                    target_server_id,
                )
                for ref in ordered_refs:
                    if ref.status is not RotationStatus.RUNNING or not ref.has_active_or_future_blocks:
                        continue
                    trim_result = await _reconcile_soft_ineligibility_for_rotation(
                        server_id=target_server_id,
                        rotation_id=ref.rotation_id,
                        user_id=user_id,
                        vacate_reason=RotationBlockVacateReason.AVAILABILITY_CHANGED,
                        now_utc=now,
                        membership=server_membership,
                        dispatcher=dispatcher,
                        uow_factory=uow_factory,
                        candidate_loader=candidate_loader,
                        use_cache=use_cache,
                        reschedule_future=can_refill_safely,
                        trim_to_uncovered_only=True,
                    )
                    if trim_result is not None:
                        soft_reconciles.append(trim_result)
                        recomputed_rotation_ids.append(ref.rotation_id)
                        if trim_result.has_changes:
                            changed_rotation_ids.append(ref.rotation_id)
            else:
                for ref in ordered_refs:
                    if ref.status is not RotationStatus.RUNNING:
                        continue
                    eligible_result = await _reconcile_eligible_user_for_rotation(
                        server_id=target_server_id,
                        rotation_id=ref.rotation_id,
                        user_id=user_id,
                        is_roster_member=ref.is_roster_member,
                        has_active_or_future_blocks=ref.has_active_or_future_blocks,
                        now_utc=now,
                        membership=server_membership,
                        dispatcher=dispatcher,
                        uow_factory=uow_factory,
                        candidate_loader=candidate_loader,
                        use_cache=use_cache,
                    )
                    if eligible_result is not None:
                        soft_reconciles.append(eligible_result)
                        recomputed_rotation_ids.append(ref.rotation_id)
                        if eligible_result.has_changes:
                            changed_rotation_ids.append(ref.rotation_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            if not isolate_server_errors:
                raise
            failed_server_ids.append(target_server_id)
            logger.exception(
                "Rotation v2 user hook reconciliation failed for user %s in server %s",
                user_id,
                target_server_id,
            )

    return build_reconcile_summary(
        recomputed_rotation_ids=recomputed_rotation_ids,
        changed_rotation_ids=changed_rotation_ids,
        evictions=evictions,
        soft_reconciles=soft_reconciles,
        failed_server_ids=failed_server_ids,
    )
