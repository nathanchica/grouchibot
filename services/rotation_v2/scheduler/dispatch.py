"""Wake reading, two-pass cross-rotation playtime reconciliation, and 7-kind wake dispatch."""

import logging
from collections.abc import Sequence
from datetime import datetime
from typing import assert_never
from uuid import UUID

from data.common.validators import ensure_utc_datetime, validate_positive_snowflake
from data.rotation_v2.constants import RotationStatus, RotationWakeKind
from data.rotation_v2.protocols import RotationUnitOfWorkFactory
from data.rotation_v2.types import NextWakeDescriptor, RotationRecord, RunningRotationRef
from data.rotation_v2.uow import run_uow_with_retry
from data.rotation_v2.validators import GetRotationInput
from services.rotation_v2.checkins import (
    expire_due_checkins_for_rotation,
    process_due_checkins_for_rotation,
)
from services.rotation_v2.effects import RotationEffectDispatcher
from services.rotation_v2.eligibility import (
    SchedulingCandidateLoaderProtocol,
    ServerMembershipSnapshot,
    validate_membership_server,
)
from services.rotation_v2.fill_lifecycle import (
    advance_due_fill_pings_for_rotation,
    expire_due_fills_for_rotation,
    rollover_due_fills_for_rotation,
)
from services.rotation_v2.grid import resolve_utc_now
from services.rotation_v2.playtime import PlaytimeBoundaryResult, reconcile_playtime_boundaries
from services.rotation_v2.scheduler.types import MembershipSnapshotProvider, RotationWakeDispatchResult
from services.rotation_v2.scheduling import replenish_rotation_horizon

logger = logging.getLogger(__name__)


def _resolve_wake_membership(
    *,
    server_id: int,
    membership_provider: MembershipSnapshotProvider | None,
) -> ServerMembershipSnapshot | None:
    """Resolves a server membership snapshot, failing closed on blocked roles when a provider misses."""
    if membership_provider is None:
        return None
    snapshot = membership_provider(server_id)
    if snapshot is not None:
        validate_membership_server(server_id=server_id, membership=snapshot)
        return snapshot
    # Return an empty incomplete snapshot rather than None: eligibility.py then skips unverified
    # members only when blocked roles are configured, so non-blocked servers and expirations keep moving.
    logger.warning(
        "Membership snapshot unavailable for server %s during rotation v2 wake dispatch; "
        "failing closed for servers with blocked roles",
        server_id,
    )
    return ServerMembershipSnapshot(server_id=server_id, is_complete=False)


async def _load_running_rotation(
    *,
    rotation_id: UUID,
    uow_factory: RotationUnitOfWorkFactory | None,
) -> RotationRecord | None:
    """Loads one rotation by ID and returns it only if it is currently running."""
    loaded = await run_uow_with_retry(
        lambda uow: uow.rotations.get(GetRotationInput(rotation_id=rotation_id)),
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.scheduler.load_running_rotation",
    )
    if loaded is None or loaded.status is not RotationStatus.RUNNING:
        return None
    return loaded


async def _list_running_rotations(
    *,
    server_id: int | None,
    uow_factory: RotationUnitOfWorkFactory | None,
) -> tuple[RunningRotationRef, ...]:
    """Lists running rotation refs globally or scoped to one server."""
    return await run_uow_with_retry(
        lambda uow: uow.rotations.list_running(server_id=server_id),
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.scheduler.list_running_rotations",
    )


async def _dispatch_playtime_boundary(
    *,
    wake: NextWakeDescriptor,
    now_utc: datetime,
    dispatcher: RotationEffectDispatcher | None,
    uow_factory: RotationUnitOfWorkFactory | None,
) -> RotationWakeDispatchResult:
    """Reconciles playtime boundaries across all sibling running rotations to prevent UUID-tie starvation."""
    if wake.rotation_id is not None:
        rotation = await _load_running_rotation(rotation_id=wake.rotation_id, uow_factory=uow_factory)
        if rotation is None:
            return RotationWakeDispatchResult(wake=wake, dispatched_at_utc=now_utc)
        running_refs = await _list_running_rotations(server_id=rotation.server_id, uow_factory=uow_factory)
        ordered_ids = [ref.rotation_id for ref in running_refs]
        if rotation.id not in ordered_ids:
            ordered_ids.append(rotation.id)
        results, failed_ids, unresolved_ids = await reconcile_server_playtime_boundaries(
            server_id=rotation.server_id,
            running_rotation_ids=ordered_ids,
            now_utc=now_utc,
            dispatcher=dispatcher,
            uow_factory=uow_factory,
        )
        resolved_msg_ids = tuple(
            dict.fromkeys(msg_id for result in results for msg_id in result.resolved_checkin_message_ids)
        )
        return RotationWakeDispatchResult(
            wake=wake,
            dispatched_at_utc=now_utc,
            server_id=rotation.server_id,
            rotation_ids=tuple(ordered_ids),
            playtime_results=results,
            resolved_checkin_message_ids=resolved_msg_ids,
            failed_rotation_ids=failed_ids,
            unresolved_playtime_conflict_rotation_ids=unresolved_ids,
        )

    # Global fallback when wake.rotation_id is absent: reconcile every running rotation grouped by server.
    all_running = await _list_running_rotations(server_id=None, uow_factory=uow_factory)
    if not all_running:
        return RotationWakeDispatchResult(wake=wake, dispatched_at_utc=now_utc)
    ids_by_server: dict[int, list[UUID]] = {}
    for ref in all_running:
        ids_by_server.setdefault(ref.server_id, []).append(ref.rotation_id)

    all_rotation_ids: list[UUID] = []
    all_results: list[PlaytimeBoundaryResult] = []
    all_failed_ids: list[UUID] = []
    all_unresolved_ids: list[UUID] = []
    for server_id in sorted(ids_by_server):
        server_rotation_ids = ids_by_server[server_id]
        all_rotation_ids.extend(server_rotation_ids)
        results, failed_ids, unresolved_ids = await reconcile_server_playtime_boundaries(
            server_id=server_id,
            running_rotation_ids=server_rotation_ids,
            now_utc=now_utc,
            dispatcher=dispatcher,
            uow_factory=uow_factory,
        )
        all_results.extend(results)
        all_failed_ids.extend(failed_ids)
        all_unresolved_ids.extend(unresolved_ids)

    resolved_msg_ids = tuple(
        dict.fromkeys(msg_id for result in all_results for msg_id in result.resolved_checkin_message_ids)
    )
    return RotationWakeDispatchResult(
        wake=wake,
        dispatched_at_utc=now_utc,
        server_id=None,
        rotation_ids=tuple(all_rotation_ids),
        playtime_results=tuple(all_results),
        resolved_checkin_message_ids=resolved_msg_ids,
        failed_rotation_ids=tuple(dict.fromkeys(all_failed_ids)),
        unresolved_playtime_conflict_rotation_ids=tuple(dict.fromkeys(all_unresolved_ids)),
    )


async def load_next_rotation_wake(
    *,
    as_of_utc: datetime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> NextWakeDescriptor | None:
    """Loads the earliest pending persisted scheduler wake across all running rotations."""
    as_of = resolve_utc_now(curr_time=as_of_utc)
    return await run_uow_with_retry(
        lambda uow: uow.wakes.get_next_wake(as_of_utc=as_of),
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.scheduler.get_next_wake",
    )


async def reconcile_server_playtime_boundaries(
    *,
    server_id: int,
    running_rotation_ids: Sequence[UUID],
    now_utc: datetime,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> tuple[tuple[PlaytimeBoundaryResult, ...], tuple[UUID, ...], tuple[UUID, ...]]:
    """Runs a two-pass playtime boundary reconciliation across one server's running rotations.

    Pass 1 closes ended sessions on every sibling rotation (even when one rotation fails or defers
    due to a cross-rotation user conflict). Pass 2 retries deferred rotations whenever Pass 1 closed
    at least one session, preventing UUID-tie starvation during cross-rotation handoffs.
    """
    validate_positive_snowflake(value=server_id, field_name="server_id")
    now = ensure_utc_datetime(now_utc)
    unique_ids = tuple(dict.fromkeys(running_rotation_ids))
    if not unique_ids:
        return (), (), ()

    results: list[PlaytimeBoundaryResult] = []
    failed_ids: list[UUID] = []
    deferred_ids: list[UUID] = []
    closed_any = False

    # Pass 1: Reconcile each rotation independently so ended sessions close before retrying conflicts.
    for rotation_id in unique_ids:
        try:
            result = await reconcile_playtime_boundaries(
                server_id=server_id,
                rotation_id=rotation_id,
                now_utc=now,
                dispatcher=dispatcher,
                uow_factory=uow_factory,
            )
        except Exception:
            logger.exception(
                "Rotation v2 playtime boundary reconciliation failed for rotation %s in server %s",
                rotation_id,
                server_id,
            )
            failed_ids.append(rotation_id)
            continue
        if result is None:
            continue
        results.append(result)
        if result.closed_sessions:
            closed_any = True
        if result.deferred_user_conflict_slot_ids:
            deferred_ids.append(rotation_id)

    unresolved_conflict_ids: list[UUID] = []
    # Pass 2: Retry deferred rotations only if Pass 1 freed at least one active user session.
    if deferred_ids and closed_any:
        for rotation_id in deferred_ids:
            try:
                retry_result = await reconcile_playtime_boundaries(
                    server_id=server_id,
                    rotation_id=rotation_id,
                    now_utc=now,
                    dispatcher=dispatcher,
                    uow_factory=uow_factory,
                )
            except Exception:
                logger.exception(
                    "Rotation v2 playtime boundary retry failed for rotation %s in server %s",
                    rotation_id,
                    server_id,
                )
                failed_ids.append(rotation_id)
                continue
            if retry_result is None:
                continue
            # Keep both Pass 1 and Pass 2 results so earlier closed sessions and check-in cleanups are preserved.
            results.append(retry_result)
            if retry_result.deferred_user_conflict_slot_ids:
                unresolved_conflict_ids.append(rotation_id)
    elif deferred_ids:
        unresolved_conflict_ids.extend(deferred_ids)

    return (
        tuple(results),
        tuple(dict.fromkeys(failed_ids)),
        tuple(dict.fromkeys(unresolved_conflict_ids)),
    )


async def dispatch_due_wake(
    *,
    wake: NextWakeDescriptor,
    now_utc: datetime | None = None,
    membership_provider: MembershipSnapshotProvider | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> RotationWakeDispatchResult:
    """Dispatches one persisted scheduler wake to its corresponding rotation v2 service."""
    now = resolve_utc_now(curr_time=now_utc)

    match wake.wake_kind:
        case RotationWakeKind.PLAYTIME_BOUNDARY:
            return await _dispatch_playtime_boundary(
                wake=wake,
                now_utc=now,
                dispatcher=dispatcher,
                uow_factory=uow_factory,
            )

        case RotationWakeKind.FILL_EXPIRE:
            if wake.rotation_id is None:
                return RotationWakeDispatchResult(wake=wake, dispatched_at_utc=now)
            rotation = await _load_running_rotation(rotation_id=wake.rotation_id, uow_factory=uow_factory)
            if rotation is None:
                return RotationWakeDispatchResult(wake=wake, dispatched_at_utc=now)
            result = await expire_due_fills_for_rotation(
                server_id=rotation.server_id,
                rotation_id=rotation.id,
                now_utc=now,
                dispatcher=dispatcher,
                uow_factory=uow_factory,
            )
            return RotationWakeDispatchResult(
                wake=wake,
                dispatched_at_utc=now,
                server_id=rotation.server_id,
                rotation_ids=(rotation.id,),
                fill_expire_result=result,
                expired_fill_message_ids=result.expired_fill_message_ids if result is not None else (),
            )

        case RotationWakeKind.CHECKIN_DEADLINE:
            if wake.rotation_id is None:
                return RotationWakeDispatchResult(wake=wake, dispatched_at_utc=now)
            rotation = await _load_running_rotation(rotation_id=wake.rotation_id, uow_factory=uow_factory)
            if rotation is None:
                return RotationWakeDispatchResult(wake=wake, dispatched_at_utc=now)
            membership = _resolve_wake_membership(
                server_id=rotation.server_id,
                membership_provider=membership_provider,
            )
            result = await expire_due_checkins_for_rotation(
                server_id=rotation.server_id,
                rotation_id=rotation.id,
                now_utc=now,
                membership=membership,
                dispatcher=dispatcher,
                uow_factory=uow_factory,
                candidate_loader=candidate_loader,
                use_cache=use_cache,
            )
            vacate = result.vacate_result if result is not None else None
            return RotationWakeDispatchResult(
                wake=wake,
                dispatched_at_utc=now,
                server_id=rotation.server_id,
                rotation_ids=(rotation.id,),
                checkin_expire_result=result,
                opened_fills=vacate.opened_fills if vacate is not None else (),
                expired_checkin_message_ids=result.expired_checkin_message_ids if result is not None else (),
                cancelled_checkin_message_ids=vacate.cancelled_checkin_message_ids if vacate is not None else (),
                cancelled_fill_message_ids=vacate.cancelled_fill_message_ids if vacate is not None else (),
            )

        case RotationWakeKind.FILL_BLOCK_ROLLOVER:
            if wake.rotation_id is None:
                return RotationWakeDispatchResult(wake=wake, dispatched_at_utc=now)
            rotation = await _load_running_rotation(rotation_id=wake.rotation_id, uow_factory=uow_factory)
            if rotation is None:
                return RotationWakeDispatchResult(wake=wake, dispatched_at_utc=now)
            membership = _resolve_wake_membership(
                server_id=rotation.server_id,
                membership_provider=membership_provider,
            )
            result = await rollover_due_fills_for_rotation(
                server_id=rotation.server_id,
                rotation_id=rotation.id,
                now_utc=now,
                membership=membership,
                dispatcher=dispatcher,
                uow_factory=uow_factory,
                candidate_loader=candidate_loader,
                use_cache=use_cache,
            )
            return RotationWakeDispatchResult(
                wake=wake,
                dispatched_at_utc=now,
                server_id=rotation.server_id,
                rotation_ids=(rotation.id,),
                fill_rollover_result=result,
                advanced_fill_pings=result.rolled_pings if result is not None else (),
            )

        case RotationWakeKind.FILL_PING_DUE:
            if wake.rotation_id is None:
                return RotationWakeDispatchResult(wake=wake, dispatched_at_utc=now)
            rotation = await _load_running_rotation(rotation_id=wake.rotation_id, uow_factory=uow_factory)
            if rotation is None:
                return RotationWakeDispatchResult(wake=wake, dispatched_at_utc=now)
            membership = _resolve_wake_membership(
                server_id=rotation.server_id,
                membership_provider=membership_provider,
            )
            result = await advance_due_fill_pings_for_rotation(
                server_id=rotation.server_id,
                rotation_id=rotation.id,
                now_utc=now,
                membership=membership,
                dispatcher=dispatcher,
                uow_factory=uow_factory,
                candidate_loader=candidate_loader,
                use_cache=use_cache,
            )
            return RotationWakeDispatchResult(
                wake=wake,
                dispatched_at_utc=now,
                server_id=rotation.server_id,
                rotation_ids=(rotation.id,),
                fill_ping_result=result,
                advanced_fill_pings=result.advanced_pings if result is not None else (),
            )

        case RotationWakeKind.CHECKIN_DUE:
            if wake.rotation_id is None:
                return RotationWakeDispatchResult(wake=wake, dispatched_at_utc=now)
            rotation = await _load_running_rotation(rotation_id=wake.rotation_id, uow_factory=uow_factory)
            if rotation is None:
                return RotationWakeDispatchResult(wake=wake, dispatched_at_utc=now)
            membership = _resolve_wake_membership(
                server_id=rotation.server_id,
                membership_provider=membership_provider,
            )
            result = await process_due_checkins_for_rotation(
                server_id=rotation.server_id,
                rotation_id=rotation.id,
                now_utc=now,
                membership=membership,
                dispatcher=dispatcher,
                uow_factory=uow_factory,
                candidate_loader=candidate_loader,
                use_cache=use_cache,
            )
            orphan_vacate = result.orphan_vacate_result if result is not None else None
            cancelled_checkin_ids = tuple(
                dict.fromkeys(
                    (
                        *(result.cancelled_stale_checkin_message_ids if result is not None else ()),
                        *(orphan_vacate.cancelled_checkin_message_ids if orphan_vacate is not None else ()),
                    )
                )
            )
            return RotationWakeDispatchResult(
                wake=wake,
                dispatched_at_utc=now,
                server_id=rotation.server_id,
                rotation_ids=(rotation.id,),
                checkin_process_result=result,
                opened_checkins=result.opened_checkins if result is not None else (),
                opened_fills=orphan_vacate.opened_fills if orphan_vacate is not None else (),
                cancelled_checkin_message_ids=cancelled_checkin_ids,
                cancelled_fill_message_ids=orphan_vacate.cancelled_fill_message_ids
                if orphan_vacate is not None
                else (),
            )

        case RotationWakeKind.HORIZON_REPLENISH:
            if wake.rotation_id is None:
                return RotationWakeDispatchResult(wake=wake, dispatched_at_utc=now)
            rotation = await _load_running_rotation(rotation_id=wake.rotation_id, uow_factory=uow_factory)
            if rotation is None:
                return RotationWakeDispatchResult(wake=wake, dispatched_at_utc=now)
            membership = _resolve_wake_membership(
                server_id=rotation.server_id,
                membership_provider=membership_provider,
            )
            result = await replenish_rotation_horizon(
                server_id=rotation.server_id,
                rotation_id=rotation.id,
                now_utc=now,
                force=False,
                membership=membership,
                dispatcher=dispatcher,
                uow_factory=uow_factory,
                candidate_loader=candidate_loader,
                use_cache=use_cache,
            )
            return RotationWakeDispatchResult(
                wake=wake,
                dispatched_at_utc=now,
                server_id=rotation.server_id,
                rotation_ids=(rotation.id,),
                horizon_replenish_result=result,
            )

        case _ as unreachable:
            assert_never(unreachable)
