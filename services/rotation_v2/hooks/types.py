"""DTOs and callback types for rotation v2 hook reconcilers and background worker."""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from data.rotation_v2.types import RotationBlockRecord, RotationRecord
from services.rotation_v2.constants import RotationBlockVacateReason
from services.rotation_v2.effects import EffectDispatchResult
from services.rotation_v2.eligibility import ServerMembershipSnapshot
from services.rotation_v2.fills import OpenedFillRequest
from services.rotation_v2.members import RemoveMemberResult
from services.rotation_v2.scheduling import ScheduleFillResult

type WaitUntilReadyFn = Callable[[], Awaitable[object]]
type IsClientInitializedFn = Callable[[], bool]
type MembershipSnapshotProvider = Callable[[int], ServerMembershipSnapshot | None]
type OfflineMembershipsProvider = Callable[[], Sequence[ServerMembershipSnapshot]]
type CharacterWarmupFn = Callable[[int, datetime], Awaitable[object]]
type ReconcileSummaryCallback = Callable[[RotationHookReconcileSummary], Awaitable[object] | None]
type OfflineDepartureSummaryCallback = Callable[[OfflineDepartureReconcileSummary], Awaitable[object] | None]


@dataclass(frozen=True, slots=True)
class RotationSoftReconcileResult:
    """Outcome of reconciling a user's soft eligibility or availability change on one running rotation."""

    rotation: RotationRecord
    user_id: int
    vacate_reason: RotationBlockVacateReason | None = None
    vacated_blocks: tuple[RotationBlockRecord, ...] = ()
    cancelled_checkin_ids: tuple[UUID, ...] = ()
    cancelled_checkin_message_ids: tuple[int, ...] = ()
    fill_result: ScheduleFillResult | None = None
    effect_result: EffectDispatchResult | None = None

    @property
    def has_changes(self) -> bool:
        """Returns True when blocks were vacated or the schedule/horizon changed."""
        return bool(
            self.vacated_blocks
            or (self.fill_result is not None and (self.fill_result.written_blocks or self.fill_result.horizon_extended))
        )


@dataclass(frozen=True, slots=True)
class RotationHookReconcileSummary:
    """Aggregated outcome of one hook reconciliation run across affected rotations."""

    recomputed_rotation_ids: tuple[UUID, ...] = ()
    changed_rotation_ids: tuple[UUID, ...] = ()
    evictions: tuple[RemoveMemberResult, ...] = ()
    soft_reconciles: tuple[RotationSoftReconcileResult, ...] = ()
    fill_results: tuple[ScheduleFillResult, ...] = ()
    opened_fills: tuple[OpenedFillRequest, ...] = ()
    cancelled_checkin_message_ids: tuple[int, ...] = ()
    cancelled_fill_message_ids: tuple[int, ...] = ()
    failed_server_ids: tuple[int, ...] = ()

    @property
    def has_changes(self) -> bool:
        """Returns True when any rotation was changed, evicted a member, or altered active prompts."""
        return bool(
            self.changed_rotation_ids
            or self.evictions
            or self.opened_fills
            or self.cancelled_checkin_message_ids
            or self.cancelled_fill_message_ids
        )

    @property
    def has_discord_actions(self) -> bool:
        """Returns True when downstream Discord handlers need to send fills or clear stale prompts."""
        return bool(self.opened_fills or self.cancelled_checkin_message_ids or self.cancelled_fill_message_ids)


@dataclass(frozen=True, slots=True)
class OfflineDepartureReconcileSummary:
    """Aggregated outcome of a startup offline-departure sweep across complete guild snapshots."""

    guilds_checked: int = 0
    departed_users_cleaned: int = 0
    rotations_updated: int = 0
    failed_server_ids: tuple[int, ...] = ()
    reconcile_summary: RotationHookReconcileSummary = RotationHookReconcileSummary()
