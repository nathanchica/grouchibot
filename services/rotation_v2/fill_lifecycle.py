"""Background fill request progression, rollover, expiration, and prompt-ID services for rotation v2."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Final
from uuid import UUID

from data.common.validators import ensure_utc_datetime, validate_positive_snowflake
from data.rotation_v2.constants import RotationFillReason, RotationFillStatus, RotationStatus
from data.rotation_v2.grid import floor_30m
from data.rotation_v2.protocols import RotationUnitOfWork, RotationUnitOfWorkFactory
from data.rotation_v2.types import (
    RotationFillRequestRecord,
    RotationRecord,
    RotationSlotRecord,
)
from data.rotation_v2.uow import run_uow_with_retry
from data.rotation_v2.validators import (
    CloseFillRequestInput,
    GetRotationInput,
    UpdateFillRequestProgressInput,
)
from services.rotation_v2.common import run_uow_with_post_commit_effects
from services.rotation_v2.constants import FILL_PING_INTERVAL_MINUTES
from services.rotation_v2.effects import (
    EffectDispatchResult,
    NonChannelPostCommitEffect,
    RotationEffectDispatcher,
    StickyBoardEffect,
    merge_post_commit_effects,
)
from services.rotation_v2.eligibility import (
    SchedulingCandidateLoaderProtocol,
    ServerMembershipSnapshot,
    validate_membership_server,
)
from services.rotation_v2.errors import RotationV2ServiceError
from services.rotation_v2.fills import (
    FillRankingTarget,
    compute_fill_request_wake_effects,
    rank_fill_candidates_batch_in_uow,
)
from services.rotation_v2.grid import resolve_fill_ping_target_block, resolve_utc_now
from services.rotation_v2.scheduling import (
    RotationPreloadInputs,
    load_preloaded_candidates,
    read_preload_inputs_in_uow,
)
from services.rotation_v2.shift_helpers import load_slot_meta_map_in_uow, scoped_preload_candidates

_FILL_PING_INTERVAL_DELTA: Final[timedelta] = timedelta(minutes=FILL_PING_INTERVAL_MINUTES)


@dataclass(frozen=True, slots=True)
class AdvancedFillPing:
    """One fill request that produced a fresh batch of candidates to ping."""

    fill_request: RotationFillRequestRecord
    slot: RotationSlotRecord
    team_name: str
    ping_user_ids: tuple[int, ...]
    previous_prompt_message_id: int | None
    remaining_candidate_count: int
    has_more_candidates: bool


@dataclass(frozen=True, slots=True)
class AdvanceFillPingsResult:
    """Outcome of advancing due 5-minute fill ping batches for a running rotation."""

    rotation: RotationRecord
    advanced_pings: tuple[AdvancedFillPing, ...] = ()
    stopped_fill_ids: tuple[UUID, ...] = ()
    effects: tuple[NonChannelPostCommitEffect, ...] = ()
    effect_result: EffectDispatchResult | None = None

    @property
    def has_changes(self) -> bool:
        """Returns True when any fill request sent a new batch or stopped pinging."""
        return bool(self.advanced_pings or self.stopped_fill_ids)


@dataclass(frozen=True, slots=True)
class RolloverFillsResult:
    """Outcome of rolling active fill requests forward onto the new current 30-minute block."""

    rotation: RotationRecord
    rolled_pings: tuple[AdvancedFillPing, ...] = ()
    silent_rolled_fill_ids: tuple[UUID, ...] = ()
    effects: tuple[NonChannelPostCommitEffect, ...] = ()
    effect_result: EffectDispatchResult | None = None

    @property
    def has_changes(self) -> bool:
        """Returns True when any active fill request rolled its target block forward."""
        return bool(self.rolled_pings or self.silent_rolled_fill_ids)


@dataclass(frozen=True, slots=True)
class ExpireFillsResult:
    """Outcome of closing active fill requests whose `gap_end_utc` has passed."""

    rotation: RotationRecord
    expired_fills: tuple[RotationFillRequestRecord, ...] = ()
    expired_fill_message_ids: tuple[int, ...] = ()
    effects: tuple[NonChannelPostCommitEffect, ...] = ()
    effect_result: EffectDispatchResult | None = None

    @property
    def has_changes(self) -> bool:
        """Returns True when at least one active fill request expired."""
        return bool(self.expired_fills)


def _excluded_users_for_fill(*, fill: RotationFillRequestRecord) -> frozenset[int]:
    """Returns users excluded from pings for `fill` (holder, or self-requester on open cover/decline)."""
    if fill.holder_user_id is not None:
        return frozenset({fill.holder_user_id})
    if fill.requested_by_user_id is not None and fill.reason in (
        RotationFillReason.COVER_REQUESTED,
        RotationFillReason.CHECKIN_DECLINED,
    ):
        return frozenset({fill.requested_by_user_id})
    return frozenset()


async def set_fill_prompt_message_id(
    *,
    server_id: int,
    fill_request_id: UUID,
    prompt_message_id: int | None,
    now_utc: datetime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> RotationFillRequestRecord:
    """Attaches or clears the Discord prompt message ID on an active fill request."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    if prompt_message_id is not None:
        validate_positive_snowflake(value=prompt_message_id, field_name="prompt_message_id")

    async def _operation(uow: RotationUnitOfWork) -> RotationFillRequestRecord:
        now = resolve_utc_now(curr_time=now_utc)
        existing = await uow.fills.get(fill_request_id=fill_request_id)
        if existing is None:
            raise RotationV2ServiceError.fill_request_not_found(fill_request_id=fill_request_id)
        rotation = await uow.rotations.get(GetRotationInput(server_id=server_id, rotation_id=existing.rotation_id))
        if rotation is None:
            raise RotationV2ServiceError.fill_request_not_found(fill_request_id=fill_request_id)
        if existing.status is not RotationFillStatus.ACTIVE or existing.prompt_message_id == prompt_message_id:
            return existing
        updated = await uow.fills.update_progress(
            UpdateFillRequestProgressInput(
                fill_request_id=fill_request_id,
                curr_time=now,
                prompt_message_id=prompt_message_id,
            )
        )
        if updated.status is RotationFillStatus.ACTIVE:
            await uow.commit()
        return updated

    return await run_uow_with_retry(
        _operation,
        uow_factory=uow_factory,
        operation_name="rotation_v2.set_fill_prompt_message_id",
    )


async def advance_due_fill_pings_for_rotation(
    *,
    server_id: int,
    rotation_id: UUID,
    now_utc: datetime | None = None,
    membership: ServerMembershipSnapshot | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> AdvanceFillPingsResult | None:
    """Ranks and records the next ping batch for active fill requests whose `next_ping_at` is due."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    validate_membership_server(server_id=server_id, membership=membership)
    read_now = resolve_utc_now(curr_time=now_utc)

    # Phase 1: Skip preloading and the locked write pass when no fill request has a due ping batch.
    async def _preload_read(uow: RotationUnitOfWork) -> RotationPreloadInputs | RotationRecord | None:
        rotation = await uow.rotations.get(GetRotationInput(server_id=server_id, rotation_id=rotation_id))
        if rotation is None or rotation.status is not RotationStatus.RUNNING:
            return None
        active = await uow.fills.list_active_for_rotation(rotation_id=rotation.id)
        has_due = any(
            fill.status is RotationFillStatus.ACTIVE
            and fill.next_ping_at is not None
            and ensure_utc_datetime(fill.next_ping_at) <= read_now
            and ensure_utc_datetime(fill.gap_end_utc) > read_now
            for fill in active
        )
        if not has_due:
            return rotation
        return await read_preload_inputs_in_uow(
            uow=uow,
            server_id=server_id,
            rotation=rotation,
            read_now=read_now,
            include_current_block=True,
        )

    preload_state = await run_uow_with_retry(
        _preload_read,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.advance_due_fill_pings.preload",
    )
    if preload_state is None:
        return None
    if isinstance(preload_state, RotationRecord):
        return AdvanceFillPingsResult(rotation=preload_state)

    preloaded = await load_preloaded_candidates(
        server_id=server_id,
        preload_inputs=preload_state,
        membership=membership,
        candidate_loader=candidate_loader,
        use_cache=use_cache,
    )

    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[AdvanceFillPingsResult | None, tuple[NonChannelPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        current_block = floor_30m(ts=now)
        locked = await uow.rotations.lock_for_update(server_id=server_id, rotation_id=rotation_id)
        if locked is None or locked.status is not RotationStatus.RUNNING:
            return None, ()

        active = await uow.fills.list_active_for_rotation(rotation_id=locked.id)
        due_fills = [
            fill
            for fill in active
            if fill.status is RotationFillStatus.ACTIVE
            and fill.next_ping_at is not None
            and ensure_utc_datetime(fill.next_ping_at) <= now
            and ensure_utc_datetime(fill.gap_end_utc) > now
        ]
        if not due_fills:
            return AdvanceFillPingsResult(rotation=locked), ()

        slot_meta = await load_slot_meta_map_in_uow(
            uow=uow,
            server_id=server_id,
            rotation_id=locked.id,
        )

        stopped_fill_ids: list[UUID] = []
        consumed_rollover = False
        pending_plans: list[tuple[RotationFillRequestRecord, datetime, tuple[int, ...], bool]] = []
        ranking_targets: list[FillRankingTarget] = []
        for fill in due_fills:
            gap_start = ensure_utc_datetime(fill.gap_start_utc)
            gap_end = ensure_utc_datetime(fill.gap_end_utc)
            if ensure_utc_datetime(fill.current_target_block_utc) < current_block:
                consumed_rollover = True
            effective_target = resolve_fill_ping_target_block(
                gap_start_utc=max(gap_start, current_block),
                gap_end_utc=gap_end,
                now_utc=now,
            )
            if effective_target is None:
                if ensure_utc_datetime(fill.current_target_block_utc) < current_block:
                    await uow.fills.update_progress(
                        UpdateFillRequestProgressInput(
                            fill_request_id=fill.id,
                            curr_time=now,
                            pinged_user_ids=(),
                            current_target_block_utc=current_block,
                            next_ping_at=None,
                        )
                    )
                else:
                    await uow.fills.update_progress(
                        UpdateFillRequestProgressInput(
                            fill_request_id=fill.id,
                            curr_time=now,
                            next_ping_at=None,
                        )
                    )
                stopped_fill_ids.append(fill.id)
                continue

            target_changed = effective_target != ensure_utc_datetime(fill.current_target_block_utc)
            already_pinged = () if target_changed else tuple(fill.pinged_user_ids)
            pending_plans.append((fill, effective_target, already_pinged, target_changed))
            ranking_targets.append(
                FillRankingTarget(
                    slot_id=fill.slot_id,
                    target_block_utc=effective_target,
                    holder_user_id=fill.holder_user_id,
                    excluded_user_ids=_excluded_users_for_fill(fill=fill),
                    already_pinged_user_ids=frozenset(already_pinged),
                )
            )

        rankings = (
            await rank_fill_candidates_batch_in_uow(
                uow=uow,
                server_id=server_id,
                rotation_id=locked.id,
                targets=ranking_targets,
                now_utc=now,
                membership=membership,
                candidate_loader=candidate_loader,
                preloaded_candidates=scoped_preload_candidates(preloaded=preloaded, rotation_id=locked.id),
                use_cache=use_cache,
            )
            if ranking_targets
            else {}
        )

        advanced_pings: list[AdvancedFillPing] = []
        effects: list[NonChannelPostCommitEffect] = []
        for fill, effective_target, already_pinged, target_changed in pending_plans:
            meta = slot_meta.get(fill.slot_id)
            if meta is None:
                continue
            team_name, slot = meta
            ranking = rankings.get((fill.slot_id, effective_target))
            batch_ids = ranking.batch.user_ids if ranking is not None else ()
            remaining = ranking.batch.remaining_unpinged_count if ranking is not None else 0
            has_more = ranking.batch.has_more if ranking is not None else False
            gap_end = ensure_utc_datetime(fill.gap_end_utc)
            candidate_next_ping = now + _FILL_PING_INTERVAL_DELTA
            next_ping_at = candidate_next_ping if has_more and candidate_next_ping < gap_end else None
            merged_pinged = tuple(dict.fromkeys((*already_pinged, *batch_ids)))

            updated = await uow.fills.update_progress(
                UpdateFillRequestProgressInput(
                    fill_request_id=fill.id,
                    curr_time=now,
                    pinged_user_ids=merged_pinged,
                    current_target_block_utc=effective_target if target_changed else fill.current_target_block_utc,
                    next_ping_at=next_ping_at,
                )
            )
            effects.extend(compute_fill_request_wake_effects(fill_request=updated))
            if batch_ids:
                advanced_pings.append(
                    AdvancedFillPing(
                        fill_request=updated,
                        slot=slot,
                        team_name=team_name,
                        ping_user_ids=batch_ids,
                        previous_prompt_message_id=fill.prompt_message_id,
                        remaining_candidate_count=remaining,
                        has_more_candidates=has_more,
                    )
                )
            else:
                stopped_fill_ids.append(updated.id)

        has_changes = bool(advanced_pings or stopped_fill_ids)
        if has_changes and consumed_rollover:
            # Emit a sticky refresh when a due ping batch advances current_target_block_utc across
            # a 30-minute boundary before rollover_due_fills_for_rotation runs.
            effects.append(
                StickyBoardEffect(
                    server_id=server_id,
                    channel_id=locked.channel_id,
                    rotation_id=locked.id,
                )
            )
        merged_effects = merge_post_commit_effects(effects)
        if has_changes:
            await uow.commit()
        return (
            AdvanceFillPingsResult(
                rotation=locked,
                advanced_pings=tuple(advanced_pings),
                stopped_fill_ids=tuple(dict.fromkeys(stopped_fill_ids)),
                effects=merged_effects if has_changes else (),
            ),
            merged_effects if has_changes else (),
        )

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name="rotation_v2.advance_due_fill_pings",
    )
    if result is None:
        return None
    return replace(result, effect_result=effect_result)


async def rollover_due_fills_for_rotation(
    *,
    server_id: int,
    rotation_id: UUID,
    now_utc: datetime | None = None,
    membership: ServerMembershipSnapshot | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> RolloverFillsResult | None:
    """Rolls active fill requests forward onto the new current block and refreshes candidates."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    validate_membership_server(server_id=server_id, membership=membership)
    read_now = resolve_utc_now(curr_time=now_utc)
    read_current_block = floor_30m(ts=read_now)

    # Phase 1: Skip preloading and the locked write pass when no active fill lags behind current_block.
    async def _preload_read(uow: RotationUnitOfWork) -> RotationPreloadInputs | RotationRecord | None:
        rotation = await uow.rotations.get(GetRotationInput(server_id=server_id, rotation_id=rotation_id))
        if rotation is None or rotation.status is not RotationStatus.RUNNING:
            return None
        active = await uow.fills.list_active_for_rotation(rotation_id=rotation.id)
        has_due = any(
            fill.status is RotationFillStatus.ACTIVE
            and ensure_utc_datetime(fill.current_target_block_utc) < read_current_block
            and ensure_utc_datetime(fill.gap_end_utc) > read_now
            for fill in active
        )
        if not has_due:
            return rotation
        return await read_preload_inputs_in_uow(
            uow=uow,
            server_id=server_id,
            rotation=rotation,
            read_now=read_now,
            include_current_block=True,
        )

    preload_state = await run_uow_with_retry(
        _preload_read,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.rollover_due_fills.preload",
    )
    if preload_state is None:
        return None
    if isinstance(preload_state, RotationRecord):
        return RolloverFillsResult(rotation=preload_state)

    preloaded = await load_preloaded_candidates(
        server_id=server_id,
        preload_inputs=preload_state,
        membership=membership,
        candidate_loader=candidate_loader,
        use_cache=use_cache,
    )

    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[RolloverFillsResult | None, tuple[NonChannelPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        current_block = floor_30m(ts=now)
        locked = await uow.rotations.lock_for_update(server_id=server_id, rotation_id=rotation_id)
        if locked is None or locked.status is not RotationStatus.RUNNING:
            return None, ()

        active = await uow.fills.list_active_for_rotation(rotation_id=locked.id)
        due_rollovers = [
            fill
            for fill in active
            if fill.status is RotationFillStatus.ACTIVE
            and ensure_utc_datetime(fill.current_target_block_utc) < current_block
            and ensure_utc_datetime(fill.gap_end_utc) > now
        ]
        if not due_rollovers:
            return RolloverFillsResult(rotation=locked), ()

        slot_meta = await load_slot_meta_map_in_uow(
            uow=uow,
            server_id=server_id,
            rotation_id=locked.id,
        )

        silent_rolled_ids: list[UUID] = []
        pending_plans: list[tuple[RotationFillRequestRecord, datetime]] = []
        ranking_targets: list[FillRankingTarget] = []
        effects: list[NonChannelPostCommitEffect] = []

        for fill in due_rollovers:
            gap_start = ensure_utc_datetime(fill.gap_start_utc)
            gap_end = ensure_utc_datetime(fill.gap_end_utc)
            target_block = resolve_fill_ping_target_block(
                gap_start_utc=max(gap_start, current_block),
                gap_end_utc=gap_end,
                now_utc=now,
            )
            if target_block is None:
                updated = await uow.fills.update_progress(
                    UpdateFillRequestProgressInput(
                        fill_request_id=fill.id,
                        curr_time=now,
                        pinged_user_ids=(),
                        current_target_block_utc=current_block,
                        next_ping_at=None,
                    )
                )
                silent_rolled_ids.append(updated.id)
                effects.extend(compute_fill_request_wake_effects(fill_request=updated))
                continue

            pending_plans.append((fill, target_block))
            ranking_targets.append(
                FillRankingTarget(
                    slot_id=fill.slot_id,
                    target_block_utc=target_block,
                    holder_user_id=fill.holder_user_id,
                    excluded_user_ids=_excluded_users_for_fill(fill=fill),
                    already_pinged_user_ids=frozenset(),
                )
            )

        rankings = (
            await rank_fill_candidates_batch_in_uow(
                uow=uow,
                server_id=server_id,
                rotation_id=locked.id,
                targets=ranking_targets,
                now_utc=now,
                membership=membership,
                candidate_loader=candidate_loader,
                preloaded_candidates=scoped_preload_candidates(preloaded=preloaded, rotation_id=locked.id),
                use_cache=use_cache,
            )
            if ranking_targets
            else {}
        )

        rolled_pings: list[AdvancedFillPing] = []
        for fill, target_block in pending_plans:
            meta = slot_meta.get(fill.slot_id)
            if meta is None:
                continue
            team_name, slot = meta
            ranking = rankings.get((fill.slot_id, target_block))
            batch_ids = ranking.batch.user_ids if ranking is not None else ()
            remaining = ranking.batch.remaining_unpinged_count if ranking is not None else 0
            has_more = ranking.batch.has_more if ranking is not None else False
            gap_end = ensure_utc_datetime(fill.gap_end_utc)
            candidate_next_ping = now + _FILL_PING_INTERVAL_DELTA
            next_ping_at = candidate_next_ping if has_more and candidate_next_ping < gap_end else None

            updated = await uow.fills.update_progress(
                UpdateFillRequestProgressInput(
                    fill_request_id=fill.id,
                    curr_time=now,
                    pinged_user_ids=batch_ids,
                    current_target_block_utc=target_block,
                    next_ping_at=next_ping_at,
                )
            )
            effects.extend(compute_fill_request_wake_effects(fill_request=updated))
            if batch_ids:
                rolled_pings.append(
                    AdvancedFillPing(
                        fill_request=updated,
                        slot=slot,
                        team_name=team_name,
                        ping_user_ids=batch_ids,
                        previous_prompt_message_id=fill.prompt_message_id,
                        remaining_candidate_count=remaining,
                        has_more_candidates=has_more,
                    )
                )
            else:
                silent_rolled_ids.append(updated.id)

        has_changes = bool(rolled_pings or silent_rolled_ids)
        if has_changes:
            effects.append(
                StickyBoardEffect(
                    server_id=server_id,
                    channel_id=locked.channel_id,
                    rotation_id=locked.id,
                )
            )
        merged_effects = merge_post_commit_effects(effects)
        if has_changes:
            await uow.commit()
        return (
            RolloverFillsResult(
                rotation=locked,
                rolled_pings=tuple(rolled_pings),
                silent_rolled_fill_ids=tuple(dict.fromkeys(silent_rolled_ids)),
                effects=merged_effects if has_changes else (),
            ),
            merged_effects if has_changes else (),
        )

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name="rotation_v2.rollover_due_fills",
    )
    if result is None:
        return None
    return replace(result, effect_result=effect_result)


async def expire_due_fills_for_rotation(
    *,
    server_id: int,
    rotation_id: UUID,
    now_utc: datetime | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> ExpireFillsResult | None:
    """Closes active fill requests whose `gap_end_utc` has arrived and refreshes the sticky board."""
    validate_positive_snowflake(value=server_id, field_name="server_id")

    async def _operation(
        uow: RotationUnitOfWork,
    ) -> tuple[ExpireFillsResult | None, tuple[NonChannelPostCommitEffect, ...]]:
        now = resolve_utc_now(curr_time=now_utc)
        locked = await uow.rotations.lock_for_update(server_id=server_id, rotation_id=rotation_id)
        if locked is None or locked.status is not RotationStatus.RUNNING:
            return None, ()

        active = await uow.fills.list_active_for_rotation(rotation_id=locked.id)
        due_expired = [
            fill
            for fill in active
            if fill.status is RotationFillStatus.ACTIVE and ensure_utc_datetime(fill.gap_end_utc) <= now
        ]
        if not due_expired:
            return ExpireFillsResult(rotation=locked), ()

        expired_fills: list[RotationFillRequestRecord] = []
        expired_msg_ids: list[int] = []
        for fill in due_expired:
            closed = await uow.fills.close(
                CloseFillRequestInput(
                    fill_request_id=fill.id,
                    status=RotationFillStatus.EXPIRED,
                    curr_time=now,
                )
            )
            expired_fills.append(closed)
            if fill.prompt_message_id is not None:
                expired_msg_ids.append(fill.prompt_message_id)

        effects: tuple[NonChannelPostCommitEffect, ...] = (
            StickyBoardEffect(
                server_id=server_id,
                channel_id=locked.channel_id,
                rotation_id=locked.id,
            ),
        )
        await uow.commit()
        return (
            ExpireFillsResult(
                rotation=locked,
                expired_fills=tuple(expired_fills),
                expired_fill_message_ids=tuple(dict.fromkeys(expired_msg_ids)),
                effects=effects,
            ),
            effects,
        )

    result, effect_result = await run_uow_with_post_commit_effects(
        operation=_operation,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        operation_name="rotation_v2.expire_due_fills",
    )
    if result is None:
        return None
    return replace(result, effect_result=effect_result)
