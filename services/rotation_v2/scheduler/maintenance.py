"""History pruning, sticky board snapshot/persistence, and startup recovery for rotation v2."""

import logging
from collections.abc import Collection
from datetime import datetime, timedelta
from uuid import UUID

from data.common.validators import ensure_utc_datetime, validate_positive_snowflake
from data.rotation_v2.constants import RotationStatus
from data.rotation_v2.grid import floor_30m
from data.rotation_v2.protocols import RotationUnitOfWork, RotationUnitOfWorkFactory
from data.rotation_v2.types import RotationPruneResult, RotationRecord
from data.rotation_v2.uow import run_uow_with_retry
from data.rotation_v2.validators import GetBlocksInput, GetRotationInput, PruneHistoryInput
from services.rotation_v2.constants import (
    BLOCK_RETENTION_HOURS,
    OPT_OUT_RETENTION_HOURS,
    PLAYTIME_SESSION_RETENTION_DAYS,
    TERMINAL_CHECKIN_RETENTION_HOURS,
    TERMINAL_FILL_RETENTION_HOURS,
)
from services.rotation_v2.effects import (
    EffectDispatchResult,
    RotationEffectDispatcher,
    SchedulerWakeEffect,
    StickyBoardEffect,
    merge_post_commit_effects,
)
from services.rotation_v2.grid import build_claimable_gaps, resolve_utc_now
from services.rotation_v2.playtime import PlaytimeBoundaryResult
from services.rotation_v2.scheduler.dispatch import reconcile_server_playtime_boundaries
from services.rotation_v2.scheduler.types import (
    RotationHistoryPruneSummary,
    RotationStartupRecoveryResult,
    StickyBoardSnapshot,
)
from services.rotation_v2.sticky import (
    StickyBoardStoreProtocol,
    StickyChannelState,
    get_sticky_board_store,
)
from utils.types import UNSET, UnsetType

logger = logging.getLogger(__name__)


async def _load_sticky_board_snapshot_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    rotation_id: UUID,
    now_utc: datetime,
) -> StickyBoardSnapshot | None:
    """Loads a rotation's sticky claim board snapshot using a single teams query."""
    rotation = await uow.rotations.get(GetRotationInput(server_id=server_id, rotation_id=rotation_id))
    if rotation is None:
        return None
    if rotation.status is not RotationStatus.RUNNING or rotation.horizon_end_utc is None:
        return StickyBoardSnapshot(rotation=rotation)

    current_block = floor_30m(ts=now_utc)
    horizon_end = ensure_utc_datetime(rotation.horizon_end_utc)
    teams = await uow.structure.list_teams(server_id=server_id, rotation_id=rotation_id)
    has_multiple_teams = len(teams) > 1
    if not teams or horizon_end <= current_block:
        return StickyBoardSnapshot(
            rotation=rotation,
            has_multiple_teams=has_multiple_teams,
        )

    slots = await uow.structure.list_slots(server_id=server_id, rotation_id=rotation_id)
    if not slots:
        return StickyBoardSnapshot(
            rotation=rotation,
            has_multiple_teams=has_multiple_teams,
        )

    blocks = await uow.schedule.get_blocks(
        GetBlocksInput(
            rotation_id=rotation_id,
            server_id=server_id,
            start_utc=current_block,
            end_utc=horizon_end,
        )
    )
    active_fills = await uow.fills.list_active_for_rotation(rotation_id=rotation_id)
    claimable_gaps = build_claimable_gaps(
        teams=teams,
        slots=slots,
        blocks=blocks,
        active_fill_requests=active_fills,
        horizon_end_utc=horizon_end,
        now_utc=now_utc,
    )
    return StickyBoardSnapshot(
        rotation=rotation,
        claimable_gaps=claimable_gaps,
        has_multiple_teams=has_multiple_teams,
    )


def build_prune_history_input(*, now_utc: datetime | None = None) -> PruneHistoryInput:
    """Computes retention cutoffs with 30-minute grid alignment for blocks and opt-outs."""
    now = resolve_utc_now(curr_time=now_utc)
    current_block = floor_30m(ts=now)
    # Blocks and opt-outs require UTC :00/:30 cutoffs; flooring ensures off-grid maintenance runs stay valid.
    return PruneHistoryInput(
        curr_time=now,
        blocks_before_utc=current_block - timedelta(hours=BLOCK_RETENTION_HOURS),
        checkins_before_utc=now - timedelta(hours=TERMINAL_CHECKIN_RETENTION_HOURS),
        fills_before_utc=now - timedelta(hours=TERMINAL_FILL_RETENTION_HOURS),
        opt_outs_before_utc=current_block - timedelta(hours=OPT_OUT_RETENTION_HOURS),
        playtime_sessions_before_utc=now - timedelta(days=PLAYTIME_SESSION_RETENTION_DAYS),
    )


async def prune_rotation_history(
    *,
    now_utc: datetime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> RotationHistoryPruneSummary:
    """Deletes expired historical rows while preserving active work and open-session blocks."""
    payload = build_prune_history_input(now_utc=now_utc)

    async def _operation(uow: RotationUnitOfWork) -> RotationPruneResult:
        result = await uow.wakes.prune_history(payload)
        await uow.commit()
        return result

    prune_result = await run_uow_with_retry(
        _operation,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.prune_history",
    )
    summary = RotationHistoryPruneSummary(
        pruned_at_utc=payload.curr_time,
        blocks_before_utc=payload.blocks_before_utc,
        checkins_before_utc=payload.checkins_before_utc,
        fills_before_utc=payload.fills_before_utc,
        opt_outs_before_utc=payload.opt_outs_before_utc,
        playtime_sessions_before_utc=payload.playtime_sessions_before_utc,
        result=prune_result,
    )
    if summary.total_deleted > 0:
        logger.info(
            "Pruned %d rotation v2 history rows (blocks=%d, checkins=%d, fills=%d, opt_outs=%d, playtime_sessions=%d)",
            summary.total_deleted,
            prune_result.deleted_blocks_count,
            prune_result.deleted_checkins_count,
            prune_result.deleted_fill_requests_count,
            prune_result.deleted_opt_outs_count,
            prune_result.deleted_playtime_sessions_count,
        )
    else:
        logger.debug("Rotation v2 history pruning removed 0 rows")
    return summary


async def load_sticky_board_snapshot(
    *,
    server_id: int,
    rotation_id: UUID,
    now_utc: datetime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> StickyBoardSnapshot | None:
    """Reads a rotation's sticky claim board snapshot for rendering or startup rehydration."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    now = resolve_utc_now(curr_time=now_utc)
    return await run_uow_with_retry(
        lambda uow: _load_sticky_board_snapshot_in_uow(
            uow=uow,
            server_id=server_id,
            rotation_id=rotation_id,
            now_utc=now,
        ),
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.load_sticky_board_snapshot",
    )


async def set_sticky_board_message_id(
    *,
    server_id: int,
    rotation_id: UUID,
    sticky_message_id: int | None,
    expected_channel_id: int | None = None,
    expected_sticky_message_id: int | UnsetType | None = UNSET,
    now_utc: datetime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> RotationRecord | None:
    """Atomically sets or clears a rotation's `sticky_message_id` with optional race guards.

    Omitting `expected_sticky_message_id` (`UNSET`) skips the sticky message compare-and-set
    guard, while passing `None` requires the row to currently have no sticky message ID.
    """
    validate_positive_snowflake(value=server_id, field_name="server_id")
    if sticky_message_id is not None:
        validate_positive_snowflake(value=sticky_message_id, field_name="sticky_message_id")
    if expected_channel_id is not None:
        validate_positive_snowflake(value=expected_channel_id, field_name="expected_channel_id")
    if not isinstance(expected_sticky_message_id, UnsetType) and expected_sticky_message_id is not None:
        validate_positive_snowflake(value=expected_sticky_message_id, field_name="expected_sticky_message_id")

    async def _operation(uow: RotationUnitOfWork) -> RotationRecord | None:
        now = resolve_utc_now(curr_time=now_utc)
        locked = await uow.rotations.lock_for_update(server_id=server_id, rotation_id=rotation_id)
        if locked is None:
            return None

        # Guard against persisting a board sent before the rotation stopped or moved channels,
        # or overwriting/clearing a newer sticky board message ID from a stale task.
        if sticky_message_id is not None and locked.status is not RotationStatus.RUNNING:
            return locked
        if expected_channel_id is not None and locked.channel_id != expected_channel_id:
            return locked
        if (
            not isinstance(expected_sticky_message_id, UnsetType)
            and locked.sticky_message_id != expected_sticky_message_id
        ):
            return locked

        if locked.sticky_message_id == sticky_message_id:
            return locked

        updated = await uow.rotations.set_sticky_message_id(
            server_id=server_id,
            rotation_id=rotation_id,
            sticky_message_id=sticky_message_id,
            curr_time=now,
        )
        await uow.commit()
        return updated

    return await run_uow_with_retry(
        _operation,
        uow_factory=uow_factory,
        operation_name="rotation_v2.set_sticky_board_message_id",
    )


async def recover_running_rotations_on_startup(
    *,
    now_utc: datetime | None = None,
    only_rotation_ids: Collection[UUID] | None = None,
    sticky_store: StickyBoardStoreProtocol | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> RotationStartupRecoveryResult:
    """Catches up missed playtime transitions and rehydrates runtime sticky boards on startup."""
    now = resolve_utc_now(curr_time=now_utc)
    target_ids = frozenset(only_rotation_ids) if only_rotation_ids is not None else None
    if target_ids is not None and not target_ids:
        return RotationStartupRecoveryResult(recovered_at_utc=now)

    # Phase 1: Discover all running rotations across servers.
    running_refs = await run_uow_with_retry(
        lambda uow: uow.rotations.list_running(),
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.startup_recovery.list_running",
    )
    if not running_refs:
        return RotationStartupRecoveryResult(recovered_at_utc=now)

    target_refs = (
        running_refs if target_ids is None else tuple(ref for ref in running_refs if ref.rotation_id in target_ids)
    )
    if not target_refs:
        return RotationStartupRecoveryResult(recovered_at_utc=now)

    # Keep sibling running rotations on each targeted server in Phase 2 so cross-rotation
    # playtime handoffs can still close sibling sessions before retrying conflicts.
    target_server_ids = {ref.server_id for ref in target_refs}
    ids_by_server: dict[int, list[UUID]] = {}
    for ref in running_refs:
        if ref.server_id in target_server_ids:
            ids_by_server.setdefault(ref.server_id, []).append(ref.rotation_id)

    # Phase 2: Run 2-pass playtime reconciliation per server with dispatcher=None so sticky effects
    # are emitted exactly once during Phase 3 rehydration.
    playtime_results: list[PlaytimeBoundaryResult] = []
    failed_rotation_ids: list[UUID] = []
    unresolved_conflict_ids: list[UUID] = []
    playtime_wake_effects: list[SchedulerWakeEffect] = []
    playtime_sticky_rotation_ids: set[UUID] = set()

    for server_id in sorted(ids_by_server):
        server_results, server_failed, server_unresolved = await reconcile_server_playtime_boundaries(
            server_id=server_id,
            running_rotation_ids=ids_by_server[server_id],
            now_utc=now,
            dispatcher=None,
            uow_factory=uow_factory,
        )
        playtime_results.extend(server_results)
        failed_rotation_ids.extend(server_failed)
        unresolved_conflict_ids.extend(server_unresolved)
        for result in server_results:
            for effect in result.effects:
                if isinstance(effect, SchedulerWakeEffect):
                    playtime_wake_effects.append(effect)
                else:
                    playtime_sticky_rotation_ids.add(effect.rotation_id)

    resolved_checkin_message_ids = tuple(
        dict.fromkeys(msg_id for result in playtime_results for msg_id in result.resolved_checkin_message_ids)
    )

    # Phase 3: Rehydrate runtime sticky store and emit one desired sticky effect per running rotation.
    resolved_sticky_store = sticky_store if sticky_store is not None else get_sticky_board_store()
    rehydrated_states: list[StickyChannelState] = []
    sticky_effects: list[StickyBoardEffect] = []

    # Include any sibling rotation whose playtime session transitioned in Phase 2 so
    # suppressed playtime StickyBoardEffects still refresh its sticky board in Phase 3.
    if target_ids is None:
        sticky_refs = running_refs
    else:
        sticky_target_ids = target_ids | playtime_sticky_rotation_ids
        sticky_refs = tuple(ref for ref in running_refs if ref.rotation_id in sticky_target_ids)

    for ref in sticky_refs:
        try:
            snapshot = await load_sticky_board_snapshot(
                server_id=ref.server_id,
                rotation_id=ref.rotation_id,
                now_utc=now,
                uow_factory=uow_factory,
            )
            if snapshot is None or snapshot.rotation.status is not RotationStatus.RUNNING:
                resolved_sticky_store.delete(rotation_id=ref.rotation_id)
                continue

            rotation = snapshot.rotation
            if snapshot.should_display and rotation.sticky_message_id is not None:
                state = StickyChannelState(
                    server_id=rotation.server_id,
                    channel_id=rotation.channel_id,
                    rotation_id=rotation.id,
                    sticky_message_id=rotation.sticky_message_id,
                    last_seen_message_id=rotation.sticky_message_id,
                    claimable_gaps=snapshot.claimable_gaps,
                    has_multiple_teams=snapshot.has_multiple_teams,
                )
                resolved_sticky_store.put(state)
                rehydrated_states.append(state)
                sticky_effects.append(
                    StickyBoardEffect(
                        server_id=rotation.server_id,
                        channel_id=rotation.channel_id,
                        rotation_id=rotation.id,
                        remove=False,
                        sticky_message_id=rotation.sticky_message_id,
                    )
                )
            elif snapshot.should_display and rotation.sticky_message_id is None:
                resolved_sticky_store.delete(rotation_id=rotation.id)
                sticky_effects.append(
                    StickyBoardEffect(
                        server_id=rotation.server_id,
                        channel_id=rotation.channel_id,
                        rotation_id=rotation.id,
                        remove=False,
                        sticky_message_id=None,
                    )
                )
            elif not snapshot.should_display and rotation.sticky_message_id is not None:
                resolved_sticky_store.delete(rotation_id=rotation.id)
                sticky_effects.append(
                    StickyBoardEffect(
                        server_id=rotation.server_id,
                        channel_id=rotation.channel_id,
                        rotation_id=rotation.id,
                        remove=True,
                        sticky_message_id=rotation.sticky_message_id,
                    )
                )
            else:
                resolved_sticky_store.delete(rotation_id=rotation.id)
        except Exception:
            logger.exception(
                "Rotation v2 startup sticky recovery failed for rotation %s in server %s",
                ref.rotation_id,
                ref.server_id,
            )
            failed_rotation_ids.append(ref.rotation_id)

    # Phase 4: Dispatch merged playtime wake nudges and sticky effects outside all DB locks.
    deduped_sticky_effects = tuple(dict.fromkeys(sticky_effects))
    merged_effects = merge_post_commit_effects(playtime_wake_effects, deduped_sticky_effects)
    effect_result: EffectDispatchResult | None = None
    if dispatcher is not None and merged_effects:
        effect_result = await dispatcher.dispatch(merged_effects, include_channel_effects=False)

    return RotationStartupRecoveryResult(
        recovered_at_utc=now,
        running_rotations_checked=len(sticky_refs),
        rehydrated_sticky_states=tuple(rehydrated_states),
        sticky_effects=deduped_sticky_effects,
        playtime_results=tuple(playtime_results),
        resolved_checkin_message_ids=resolved_checkin_message_ids,
        failed_rotation_ids=tuple(dict.fromkeys(failed_rotation_ids)),
        unresolved_playtime_conflict_rotation_ids=tuple(dict.fromkeys(unresolved_conflict_ids)),
        effect_result=effect_result,
    )
