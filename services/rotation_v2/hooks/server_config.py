"""Discord-free server blocked-role config hook reconciler for rotation v2."""

import logging
from datetime import datetime
from uuid import UUID

from data.common.validators import validate_positive_snowflake
from data.rotation_v2.constants import RotationStatus
from data.rotation_v2.protocols import RotationChannelCacheProtocol, RotationUnitOfWorkFactory
from data.rotation_v2.uow import run_uow_with_retry
from data.server_config.queries import get_server_config
from services.rotation_v2.constants import RotationMemberRemoveReason
from services.rotation_v2.effects import RotationEffectDispatcher
from services.rotation_v2.eligibility import (
    RotationEligibilityFailure,
    SchedulingCandidateLoaderProtocol,
    ServerMembershipSnapshot,
    validate_membership_server,
)
from services.rotation_v2.grid import resolve_utc_now
from services.rotation_v2.hooks.common import (
    build_reconcile_summary,
    evict_users_for_rotation,
    load_server_member_and_holder_map_in_uow,
    rotation_sort_key,
    server_definitely_has_no_rotations,
)
from services.rotation_v2.hooks.types import RotationHookReconcileSummary
from services.rotation_v2.members import RemoveMemberResult
from services.rotation_v2.scheduling import ScheduleFillResult, fill_open_blocks_for_rotation

logger = logging.getLogger(__name__)


async def reconcile_server_config_update(
    *,
    server_id: int,
    now_utc: datetime | None = None,
    membership: ServerMembershipSnapshot | None = None,
    channel_cache: RotationChannelCacheProtocol | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> RotationHookReconcileSummary:
    """Evicts newly blocked-role members/holders and refills running rotations after config changes."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    validate_membership_server(server_id=server_id, membership=membership)
    now = resolve_utc_now(curr_time=now_utc)

    if server_definitely_has_no_rotations(
        server_id=server_id,
        channel_cache=channel_cache,
        running_only=False,
    ):
        return RotationHookReconcileSummary()

    # Phase 1: Load authoritative blocked roles and server roster/holder mappings.
    server_config = await get_server_config(server_id=server_id, use_cache=use_cache)
    blocked_role_ids = frozenset(server_config.blocked_role_ids)
    # Without a complete membership snapshot we cannot evaluate blocked roles for all members,
    # so skip rather than leaving blocked holders un-evicted or refilling unguarded.
    if blocked_role_ids and (membership is None or not membership.is_complete):
        reason = (
            "no membership snapshot was provided" if membership is None else "the membership snapshot is incomplete"
        )
        logger.warning(
            "Skipping server-config rotation reconciliation for server %s: blocked roles are configured but %s",
            server_id,
            reason,
        )
        return RotationHookReconcileSummary()

    if blocked_role_ids:
        rotation_meta, users_by_rotation = await run_uow_with_retry(
            lambda uow: load_server_member_and_holder_map_in_uow(
                uow=uow,
                server_id=server_id,
                now_utc=now,
                scan_running_holders=True,
            ),
            uow_factory=uow_factory,
            idempotent=True,
            operation_name="rotation_v2.hooks.reconcile_server_config_update.load",
        )
    else:
        # When no blocked roles are configured, skip scanning full rosters and stopped rotations.
        running_refs = await run_uow_with_retry(
            lambda uow: uow.rotations.list_running(server_id=server_id),
            uow_factory=uow_factory,
            idempotent=True,
            operation_name="rotation_v2.hooks.reconcile_server_config_update.load_running",
        )
        rotation_meta = {ref.rotation_id: (RotationStatus.RUNNING, ref.started_at) for ref in running_refs}
        users_by_rotation = {}
    if not rotation_meta:
        return RotationHookReconcileSummary()

    recomputed_rotation_ids: list[UUID] = []
    changed_rotation_ids: list[UUID] = []
    evictions: list[RemoveMemberResult] = []
    fill_results: list[ScheduleFillResult] = []

    ordered_rotation_ids = sorted(
        rotation_meta,
        key=lambda rid: rotation_sort_key(started_at=rotation_meta[rid][1], rotation_id=rid),
    )

    # Phase 2: Evict newly restricted users per rotation (batch-excluding peers), then refill running schedules.
    for rotation_id in ordered_rotation_ids:
        status, _ = rotation_meta[rotation_id]
        rotation_evictions: tuple[RemoveMemberResult, ...] = ()
        if blocked_role_ids and membership is not None:
            restricted_ids = [
                uid
                for uid in sorted(users_by_rotation.get(rotation_id, set()))
                if RotationEligibilityFailure.BLOCKED_ROLE
                in membership.check_membership(user_id=uid, blocked_role_ids=blocked_role_ids)
            ]
            if restricted_ids:
                rotation_evictions = await evict_users_for_rotation(
                    server_id=server_id,
                    rotation_id=rotation_id,
                    user_ids=restricted_ids,
                    reason=RotationMemberRemoveReason.RESTRICTED,
                    now_utc=now,
                    membership=membership,
                    dispatcher=dispatcher,
                    uow_factory=uow_factory,
                    candidate_loader=candidate_loader,
                    use_cache=use_cache,
                )
                evictions.extend(rotation_evictions)
                if rotation_evictions:
                    recomputed_rotation_ids.append(rotation_id)
                    changed_rotation_ids.append(rotation_id)

        if status is not RotationStatus.RUNNING:
            continue

        # When no eviction ran a future refill on this running rotation, run one so newly unblocked
        # roster members immediately fill open future blocks.
        ran_future_fill = any(ev.fill_result is not None for ev in rotation_evictions)
        if not ran_future_fill:
            fill_result = await fill_open_blocks_for_rotation(
                server_id=server_id,
                rotation_id=rotation_id,
                now_utc=now,
                membership=membership,
                dispatcher=dispatcher,
                uow_factory=uow_factory,
                candidate_loader=candidate_loader,
                use_cache=use_cache,
            )
            if fill_result is not None:
                fill_results.append(fill_result)
                recomputed_rotation_ids.append(rotation_id)
                if fill_result.written_blocks or fill_result.horizon_extended:
                    changed_rotation_ids.append(rotation_id)

    return build_reconcile_summary(
        recomputed_rotation_ids=recomputed_rotation_ids,
        changed_rotation_ids=changed_rotation_ids,
        evictions=evictions,
        fill_results=fill_results,
    )
