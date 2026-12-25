"""Shared helpers for rotation v2 hook reconcilers."""

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from data.common.validators import ensure_utc_datetime
from data.rotation_v2.cache import get_rotation_channel_cache
from data.rotation_v2.constants import RotationStatus
from data.rotation_v2.protocols import (
    RotationChannelCacheProtocol,
    RotationUnitOfWork,
    RotationUnitOfWorkFactory,
)
from services.rotation_v2.common import RotationRef
from services.rotation_v2.constants import RotationMemberRemoveReason
from services.rotation_v2.effects import RotationEffectDispatcher
from services.rotation_v2.eligibility import SchedulingCandidateLoaderProtocol, ServerMembershipSnapshot
from services.rotation_v2.fills import OpenedFillRequest
from services.rotation_v2.hooks.types import RotationHookReconcileSummary, RotationSoftReconcileResult
from services.rotation_v2.members import RemoveMemberResult, evict_member_from_rotation
from services.rotation_v2.scheduling import ScheduleFillResult

_MIN_UTC: Final[datetime] = datetime.min.replace(tzinfo=UTC)


def _coalesce_eviction_opened_fills(
    *,
    evictions: Sequence[RemoveMemberResult],
) -> tuple[tuple[RemoveMemberResult, ...], tuple[OpenedFillRequest, ...]]:
    """Drops fills cancelled by later evictions in the same batch and carries unsent initial pings."""
    if not evictions:
        return (), ()

    # Track live opened fills by fill ID so later evictions can drop superseded rows and carry over
    # initial pings that have not been posted to Discord yet.
    live_fills_by_id: dict[UUID, tuple[int, OpenedFillRequest]] = {}
    carried_pings_by_key: dict[tuple[UUID, UUID, datetime], list[int]] = {}
    per_eviction_fills: list[list[OpenedFillRequest]] = [[] for _ in evictions]

    for idx, eviction in enumerate(evictions):
        for cancelled_id in eviction.cancelled_fill_ids:
            removed = live_fills_by_id.pop(cancelled_id, None)
            if removed is None:
                continue
            removed_idx, removed_opened = removed
            per_eviction_fills[removed_idx] = [
                item for item in per_eviction_fills[removed_idx] if item.fill_request.id != cancelled_id
            ]
            if removed_opened.initial_ping_user_ids:
                key = (
                    removed_opened.fill_request.rotation_id,
                    removed_opened.fill_request.slot_id,
                    ensure_utc_datetime(removed_opened.fill_request.current_target_block_utc),
                )
                carried_pings_by_key.setdefault(key, []).extend(removed_opened.initial_ping_user_ids)

        for opened in eviction.opened_fills:
            key = (
                opened.fill_request.rotation_id,
                opened.fill_request.slot_id,
                ensure_utc_datetime(opened.fill_request.current_target_block_utc),
            )
            carried = carried_pings_by_key.pop(key, None)
            if carried:
                persisted_set = frozenset(opened.fill_request.pinged_user_ids)
                merged_pings = tuple(
                    dict.fromkeys(
                        (
                            *(uid for uid in carried if uid in persisted_set),
                            *opened.initial_ping_user_ids,
                        )
                    )
                )
                if merged_pings != opened.initial_ping_user_ids:
                    opened = replace(opened, initial_ping_user_ids=merged_pings)
            live_fills_by_id[opened.fill_request.id] = (idx, opened)
            per_eviction_fills[idx].append(opened)

    rebuilt_evictions: list[RemoveMemberResult] = []
    flattened_fills: list[OpenedFillRequest] = []
    for eviction, live_list in zip(evictions, per_eviction_fills, strict=True):
        live_tuple = tuple(live_list)
        if live_tuple != eviction.opened_fills:
            rebuilt_evictions.append(replace(eviction, opened_fills=live_tuple))
        else:
            rebuilt_evictions.append(eviction)
        flattened_fills.extend(live_tuple)

    return tuple(rebuilt_evictions), tuple(flattened_fills)


def rotation_sort_key(*, started_at: datetime | None, rotation_id: UUID) -> tuple[bool, datetime, UUID]:
    """Builds the deterministic `(started_at ASC NULLS LAST, rotation_id ASC)` sort key."""
    if started_at is None:
        return (True, _MIN_UTC, rotation_id)
    return (False, ensure_utc_datetime(started_at), rotation_id)


def server_definitely_has_no_rotations(
    *,
    server_id: int,
    channel_cache: RotationChannelCacheProtocol | None,
    running_only: bool,
) -> bool:
    """Returns True only when the warm channel-binding cache proves `server_id` has no target rotations."""
    resolved_cache = channel_cache if channel_cache is not None else get_rotation_channel_cache()
    cached_bindings = resolved_cache.peek_server_bindings(server_id=server_id)
    if cached_bindings is None:
        return False
    if running_only:
        return not any(binding.is_running for binding in cached_bindings.values())
    return not cached_bindings


def build_reconcile_summary(
    *,
    recomputed_rotation_ids: Sequence[UUID] = (),
    changed_rotation_ids: Sequence[UUID] = (),
    evictions: Sequence[RemoveMemberResult] = (),
    soft_reconciles: Sequence[RotationSoftReconcileResult] = (),
    fill_results: Sequence[ScheduleFillResult] = (),
    failed_server_ids: Sequence[int] = (),
) -> RotationHookReconcileSummary:
    """Combines per-rotation outcomes and deduplicates downstream Discord message actions."""
    coalesced_evictions, opened_fills = _coalesce_eviction_opened_fills(evictions=evictions)
    cancelled_checkin_msg_ids: list[int] = []
    cancelled_fill_msg_ids: list[int] = []

    for eviction in coalesced_evictions:
        cancelled_checkin_msg_ids.extend(eviction.cancelled_checkin_message_ids)
        cancelled_fill_msg_ids.extend(eviction.cancelled_fill_message_ids)

    for soft_result in soft_reconciles:
        cancelled_checkin_msg_ids.extend(soft_result.cancelled_checkin_message_ids)

    return RotationHookReconcileSummary(
        recomputed_rotation_ids=tuple(dict.fromkeys(recomputed_rotation_ids)),
        changed_rotation_ids=tuple(dict.fromkeys(changed_rotation_ids)),
        evictions=coalesced_evictions,
        soft_reconciles=tuple(soft_reconciles),
        fill_results=tuple(fill_results),
        opened_fills=opened_fills,
        cancelled_checkin_message_ids=tuple(dict.fromkeys(cancelled_checkin_msg_ids)),
        cancelled_fill_message_ids=tuple(dict.fromkeys(cancelled_fill_msg_ids)),
        failed_server_ids=tuple(dict.fromkeys(failed_server_ids)),
    )


async def load_server_member_and_holder_map_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    now_utc: datetime,
    scan_running_holders: bool,
    target_user_ids: frozenset[int] | None = None,
) -> tuple[dict[UUID, tuple[RotationStatus, datetime | None]], dict[UUID, set[int]]]:
    """Loads server roster memberships and optionally active/future block holders on running rotations."""
    # Run sequentially on the single UoW session (SQLAlchemy AsyncSession forbids concurrent ops).
    roster_entries = await uow.roster.list_server_roster_members(server_id=server_id)
    running_refs = await uow.rotations.list_running(server_id=server_id)

    rotation_meta: dict[UUID, tuple[RotationStatus, datetime | None]] = {}
    users_by_rotation: dict[UUID, set[int]] = {}
    for entry in roster_entries:
        rotation_meta[entry.rotation_id] = (entry.status, entry.started_at)
        if target_user_ids is None or entry.user_id in target_user_ids:
            users_by_rotation.setdefault(entry.rotation_id, set()).add(entry.user_id)

    for running_ref in running_refs:
        # Overwrite so a rotation started between the two READ COMMITTED queries is not kept as STOPPED.
        rotation_meta[running_ref.rotation_id] = (RotationStatus.RUNNING, running_ref.started_at)

    if scan_running_holders and running_refs:
        running_ids = {running_ref.rotation_id for running_ref in running_refs}
        needs_holder_scan = target_user_ids is None or any(
            not target_user_ids.issubset(users_by_rotation.get(rid, set())) for rid in running_ids
        )
        if needs_holder_scan:
            # One server-scoped DISTINCT query avoids per-rotation get_blocks fan-out on e2-micro.
            holder_pairs = await uow.roster.list_server_running_block_holders(
                server_id=server_id,
                curr_time=now_utc,
            )
            for rotation_id, holder_uid in holder_pairs:
                if rotation_id not in running_ids:
                    continue
                if target_user_ids is None or holder_uid in target_user_ids:
                    users_by_rotation.setdefault(rotation_id, set()).add(holder_uid)

    return rotation_meta, users_by_rotation


async def evict_users_for_rotation(
    *,
    server_id: int,
    rotation_id: UUID,
    user_ids: Sequence[int],
    reason: RotationMemberRemoveReason,
    now_utc: datetime,
    membership: ServerMembershipSnapshot | None,
    dispatcher: RotationEffectDispatcher | None,
    uow_factory: RotationUnitOfWorkFactory | None,
    candidate_loader: SchedulingCandidateLoaderProtocol | None,
    use_cache: bool,
    reschedule_future: bool = True,
    open_imminent_fills: bool = True,
) -> tuple[RemoveMemberResult, ...]:
    """Evicts one or more users from a rotation while excluding peer users from refills."""
    unique_ids = tuple(sorted(dict.fromkeys(user_ids)))
    peer_excluded: frozenset[int] = frozenset(unique_ids) if len(unique_ids) > 1 else frozenset()
    # Track initial pings from fills opened earlier in this same batch (not yet sent to Discord)
    # so superseding fills do not carry them forward and merge past FILL_PING_BATCH_SIZE.
    unsent_ping_user_ids_by_fill: dict[UUID, frozenset[int]] = {}
    evictions: list[RemoveMemberResult] = []
    for uid in unique_ids:
        eviction = await evict_member_from_rotation(
            server_id=server_id,
            rotation=RotationRef.by_id(rotation_id),
            user_id=uid,
            reason=reason,
            additional_excluded_user_ids=peer_excluded,
            reschedule_future=reschedule_future,
            open_imminent_fills=open_imminent_fills,
            unsent_ping_user_ids_by_fill=unsent_ping_user_ids_by_fill,
            now_utc=now_utc,
            membership=membership,
            dispatcher=dispatcher,
            uow_factory=uow_factory,
            candidate_loader=candidate_loader,
            use_cache=use_cache,
        )
        if eviction is not None:
            evictions.append(eviction)
            for cancelled_id in eviction.cancelled_fill_ids:
                unsent_ping_user_ids_by_fill.pop(cancelled_id, None)
            for opened in eviction.opened_fills:
                if opened.initial_ping_user_ids:
                    unsent_ping_user_ids_by_fill[opened.fill_request.id] = frozenset(opened.initial_ping_user_ids)
    coalesced_evictions, _ = _coalesce_eviction_opened_fills(evictions=evictions)
    return coalesced_evictions
