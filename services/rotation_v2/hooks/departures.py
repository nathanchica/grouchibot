"""Discord-free guild and offline departure hook reconcilers for rotation v2."""

import asyncio
import logging
from collections.abc import Sequence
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
from services.rotation_v2.hooks.types import (
    OfflineDepartureReconcileSummary,
    RotationHookReconcileSummary,
)
from services.rotation_v2.members import RemoveMemberResult

logger = logging.getLogger(__name__)


async def _evict_departed_users_by_rotation(
    *,
    server_id: int,
    rotation_meta: dict[UUID, tuple[RotationStatus, datetime | None]],
    users_by_rotation: dict[UUID, set[int]],
    now_utc: datetime,
    membership: ServerMembershipSnapshot | None,
    dispatcher: RotationEffectDispatcher | None,
    uow_factory: RotationUnitOfWorkFactory | None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None,
    use_cache: bool,
    reschedule_future: bool = True,
    open_imminent_fills: bool = True,
) -> RotationHookReconcileSummary:
    """Evicts mapped departed users per rotation in deterministic start order with peer exclusion."""
    if not users_by_rotation:
        return RotationHookReconcileSummary()

    recomputed_rotation_ids: list[UUID] = []
    changed_rotation_ids: list[UUID] = []
    evictions: list[RemoveMemberResult] = []
    ordered_rotation_ids = sorted(
        users_by_rotation,
        key=lambda rid: rotation_sort_key(started_at=rotation_meta[rid][1], rotation_id=rid),
    )
    for rotation_id in ordered_rotation_ids:
        rotation_evictions = await evict_users_for_rotation(
            server_id=server_id,
            rotation_id=rotation_id,
            user_ids=sorted(users_by_rotation[rotation_id]),
            reason=RotationMemberRemoveReason.GUILD_LEFT,
            now_utc=now_utc,
            membership=membership,
            dispatcher=dispatcher,
            uow_factory=uow_factory,
            candidate_loader=candidate_loader,
            use_cache=use_cache,
            reschedule_future=reschedule_future,
            open_imminent_fills=open_imminent_fills,
        )
        if rotation_evictions:
            evictions.extend(rotation_evictions)
            recomputed_rotation_ids.append(rotation_id)
            changed_rotation_ids.append(rotation_id)

    return build_reconcile_summary(
        recomputed_rotation_ids=recomputed_rotation_ids,
        changed_rotation_ids=changed_rotation_ids,
        evictions=evictions,
    )


async def reconcile_departed_guild_members(
    *,
    server_id: int,
    user_ids: Sequence[int],
    now_utc: datetime | None = None,
    membership: ServerMembershipSnapshot | None = None,
    channel_cache: RotationChannelCacheProtocol | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> RotationHookReconcileSummary:
    """Removes departed guild members from all rotations in `server_id` and re-covers affected schedules."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    validate_membership_server(server_id=server_id, membership=membership)
    target_user_ids = tuple(dict.fromkeys(user_ids))
    for uid in target_user_ids:
        validate_positive_snowflake(value=uid, field_name="user_id")
    if not target_user_ids:
        return RotationHookReconcileSummary()

    now = resolve_utc_now(curr_time=now_utc)
    if server_definitely_has_no_rotations(
        server_id=server_id,
        channel_cache=channel_cache,
        running_only=False,
    ):
        return RotationHookReconcileSummary()

    # Phase 1: Discover affected rotations using the indexed single-user fast path or batch scan.
    if len(target_user_ids) == 1:
        single_uid = target_user_ids[0]
        memberships = await run_uow_with_retry(
            lambda uow: uow.roster.list_user_memberships(
                user_id=single_uid,
                curr_time=now,
                server_id=server_id,
            ),
            uow_factory=uow_factory,
            idempotent=True,
            operation_name="rotation_v2.hooks.reconcile_departed.single",
        )
        rotation_meta = {ref.rotation_id: (ref.status, ref.started_at) for ref in memberships}
        users_by_rotation = {ref.rotation_id: {single_uid} for ref in memberships}
    else:
        target_user_set = frozenset(target_user_ids)
        rotation_meta, users_by_rotation = await run_uow_with_retry(
            lambda uow: load_server_member_and_holder_map_in_uow(
                uow=uow,
                server_id=server_id,
                now_utc=now,
                scan_running_holders=True,
                target_user_ids=target_user_set,
            ),
            uow_factory=uow_factory,
            idempotent=True,
            operation_name="rotation_v2.hooks.reconcile_departed.batch",
        )

    # When no membership snapshot is supplied and blocked roles are configured, still evict the
    # departed user(s) while skipping refills and fill pings so unverified blocked-role teammates
    # are never auto-scheduled or pinged (even if a stopped rotation starts before Phase 2 locks).
    can_refill_safely = True
    if users_by_rotation and membership is None:
        server_config = await get_server_config(server_id=server_id, use_cache=use_cache)
        if server_config.blocked_role_ids:
            can_refill_safely = False
            logger.warning(
                "Skipping rotation refills and fill pings after member departure in server %s: "
                "blocked roles are configured but no membership snapshot was provided",
                server_id,
            )

    # Phase 2: Evict departed users per rotation in deterministic start order with peer exclusion.
    return await _evict_departed_users_by_rotation(
        server_id=server_id,
        rotation_meta=rotation_meta,
        users_by_rotation=users_by_rotation,
        now_utc=now,
        membership=membership,
        dispatcher=dispatcher,
        uow_factory=uow_factory,
        candidate_loader=candidate_loader,
        use_cache=use_cache,
        reschedule_future=can_refill_safely,
        open_imminent_fills=can_refill_safely,
    )


async def reconcile_offline_departures(
    *,
    server_memberships: Sequence[ServerMembershipSnapshot],
    now_utc: datetime | None = None,
    channel_cache: RotationChannelCacheProtocol | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None = None,
    use_cache: bool = True,
) -> OfflineDepartureReconcileSummary:
    """Reconciles roster members and running holders absent from complete server membership snapshots."""
    now = resolve_utc_now(curr_time=now_utc)

    # Keep the first complete snapshot per server; never evict based on incomplete/unchunked snapshots.
    complete_by_server: dict[int, ServerMembershipSnapshot] = {}
    for snapshot in server_memberships:
        if not snapshot.is_complete:
            continue
        complete_by_server.setdefault(snapshot.server_id, snapshot)

    guilds_checked = 0
    cleaned_guild_users: set[tuple[int, int]] = set()
    updated_rotation_ids: set[UUID] = set()
    recomputed_rotation_ids: list[UUID] = []
    changed_rotation_ids: list[UUID] = []
    evictions: list[RemoveMemberResult] = []
    failed_server_ids: list[int] = []

    for server_id, snapshot in sorted(complete_by_server.items()):
        if server_definitely_has_no_rotations(
            server_id=server_id,
            channel_cache=channel_cache,
            running_only=False,
        ):
            continue

        guilds_checked += 1
        try:
            rotation_meta, users_by_rotation = await run_uow_with_retry(
                lambda uow, sid=server_id: load_server_member_and_holder_map_in_uow(
                    uow=uow,
                    server_id=sid,
                    now_utc=now,
                    scan_running_holders=True,
                ),
                uow_factory=uow_factory,
                idempotent=True,
                operation_name="rotation_v2.hooks.offline_departures.load",
            )
            departed_by_rotation = {
                rid: departed
                for rid, uids in users_by_rotation.items()
                if (departed := {uid for uid in uids if uid not in snapshot.member_role_ids_by_user})
            }
            if not departed_by_rotation:
                continue

            # Reuse the single guild scan directly instead of re-reading roster/holders per server.
            summary = await _evict_departed_users_by_rotation(
                server_id=server_id,
                rotation_meta=rotation_meta,
                users_by_rotation=departed_by_rotation,
                now_utc=now,
                membership=snapshot,
                dispatcher=dispatcher,
                uow_factory=uow_factory,
                candidate_loader=candidate_loader,
                use_cache=use_cache,
            )
            recomputed_rotation_ids.extend(summary.recomputed_rotation_ids)
            changed_rotation_ids.extend(summary.changed_rotation_ids)
            evictions.extend(summary.evictions)
            for eviction in summary.evictions:
                cleaned_guild_users.add((server_id, eviction.removed_user_id))
                updated_rotation_ids.add(eviction.rotation.id)
            updated_rotation_ids.update(summary.changed_rotation_ids)
        except asyncio.CancelledError:
            raise
        except Exception:
            failed_server_ids.append(server_id)
            logger.exception("Offline departure reconciliation failed for server %s", server_id)

    return OfflineDepartureReconcileSummary(
        guilds_checked=guilds_checked,
        departed_users_cleaned=len(cleaned_guild_users),
        rotations_updated=len(updated_rotation_ids),
        failed_server_ids=tuple(failed_server_ids),
        reconcile_summary=build_reconcile_summary(
            recomputed_rotation_ids=recomputed_rotation_ids,
            changed_rotation_ids=changed_rotation_ids,
            evictions=evictions,
        ),
    )
