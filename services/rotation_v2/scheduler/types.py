"""DTOs and callback types for the rotation v2 background wake scheduler and maintenance."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from data.rotation_v2.constants import RotationStatus
from data.rotation_v2.types import NextWakeDescriptor, RotationPruneResult, RotationRecord
from services.rotation_v2.checkins import ExpireDueCheckinsResult, OpenedCheckin, ProcessDueCheckinsResult
from services.rotation_v2.effects import EffectDispatchFailure, EffectDispatchResult, StickyBoardEffect
from services.rotation_v2.eligibility import ServerMembershipSnapshot
from services.rotation_v2.fill_lifecycle import (
    AdvancedFillPing,
    AdvanceFillPingsResult,
    ExpireFillsResult,
    RolloverFillsResult,
)
from services.rotation_v2.fills import OpenedFillRequest
from services.rotation_v2.playtime import PlaytimeBoundaryResult
from services.rotation_v2.scheduling import ScheduleFillResult
from services.rotation_v2.sticky import ClaimableGapDescriptor, StickyChannelState

type WaitUntilReadyFn = Callable[[], Awaitable[object]]
type IsClientInitializedFn = Callable[[], bool]
type MembershipSnapshotProvider = Callable[[int], ServerMembershipSnapshot | None]
type WakeDispatchCallback = Callable[[RotationWakeDispatchResult], Awaitable[object] | None]
type StartupRecoveryCallback = Callable[[RotationStartupRecoveryResult], Awaitable[object] | None]


@dataclass(frozen=True, slots=True)
class StickyBoardSnapshot:
    """Loaded sticky claim board data for one rotation at a point in time."""

    rotation: RotationRecord
    claimable_gaps: tuple[ClaimableGapDescriptor, ...] = ()
    has_multiple_teams: bool = False

    @property
    def should_display(self) -> bool:
        """Returns True when the rotation is running and has at least one claimable gap."""
        return self.rotation.status is RotationStatus.RUNNING and bool(self.claimable_gaps)


@dataclass(frozen=True, slots=True)
class RotationWakeDispatchResult:
    """Outcome of dispatching one due persisted scheduler wake."""

    wake: NextWakeDescriptor
    dispatched_at_utc: datetime
    server_id: int | None = None
    rotation_ids: tuple[UUID, ...] = ()
    playtime_results: tuple[PlaytimeBoundaryResult, ...] = ()
    checkin_process_result: ProcessDueCheckinsResult | None = None
    checkin_expire_result: ExpireDueCheckinsResult | None = None
    fill_ping_result: AdvanceFillPingsResult | None = None
    fill_rollover_result: RolloverFillsResult | None = None
    fill_expire_result: ExpireFillsResult | None = None
    horizon_replenish_result: ScheduleFillResult | None = None
    opened_checkins: tuple[OpenedCheckin, ...] = ()
    opened_fills: tuple[OpenedFillRequest, ...] = ()
    advanced_fill_pings: tuple[AdvancedFillPing, ...] = ()
    resolved_checkin_message_ids: tuple[int, ...] = ()
    expired_checkin_message_ids: tuple[int, ...] = ()
    cancelled_checkin_message_ids: tuple[int, ...] = ()
    expired_fill_message_ids: tuple[int, ...] = ()
    cancelled_fill_message_ids: tuple[int, ...] = ()
    failed_rotation_ids: tuple[UUID, ...] = ()
    unresolved_playtime_conflict_rotation_ids: tuple[UUID, ...] = ()

    @property
    def has_changes(self) -> bool:
        """Returns True when any underlying rotation state or schedule changed."""
        if any(result.has_changes for result in self.playtime_results):
            return True
        if self.checkin_process_result is not None and self.checkin_process_result.has_changes:
            return True
        if self.checkin_expire_result is not None and self.checkin_expire_result.has_changes:
            return True
        if self.fill_ping_result is not None and self.fill_ping_result.has_changes:
            return True
        if self.fill_rollover_result is not None and self.fill_rollover_result.has_changes:
            return True
        if self.fill_expire_result is not None and self.fill_expire_result.has_changes:
            return True
        return self.horizon_replenish_result is not None and bool(
            self.horizon_replenish_result.written_blocks or self.horizon_replenish_result.horizon_extended
        )

    @property
    def has_discord_actions(self) -> bool:
        """Returns True when downstream Discord handlers need to send, edit, or clean up messages."""
        return bool(
            self.opened_checkins
            or self.opened_fills
            or self.advanced_fill_pings
            or self.resolved_checkin_message_ids
            or self.expired_checkin_message_ids
            or self.cancelled_checkin_message_ids
            or self.expired_fill_message_ids
            or self.cancelled_fill_message_ids
        )

    @property
    def effect_failures(self) -> tuple[EffectDispatchFailure, ...]:
        """Collects post-commit effect-dispatch failures across all nested wake service results."""
        failures: list[EffectDispatchFailure] = []
        for playtime_result in self.playtime_results:
            if playtime_result.effect_result is not None:
                failures.extend(playtime_result.effect_result.failures)
        nested_results = (
            self.checkin_process_result,
            self.checkin_expire_result,
            self.fill_ping_result,
            self.fill_rollover_result,
            self.fill_expire_result,
            self.horizon_replenish_result,
        )
        for nested in nested_results:
            if nested is not None and nested.effect_result is not None:
                failures.extend(nested.effect_result.failures)
        return tuple(failures)

    @property
    def has_failures(self) -> bool:
        """Returns True when any rotation raised an error, kept a playtime conflict, or failed effect dispatch."""
        return bool(self.failed_rotation_ids or self.unresolved_playtime_conflict_rotation_ids or self.effect_failures)


@dataclass(frozen=True, slots=True)
class RotationStartupRecoveryResult:
    """Outcome of reconciling running rotations and rehydrating sticky boards after restart."""

    recovered_at_utc: datetime
    running_rotations_checked: int = 0
    rehydrated_sticky_states: tuple[StickyChannelState, ...] = ()
    sticky_effects: tuple[StickyBoardEffect, ...] = ()
    playtime_results: tuple[PlaytimeBoundaryResult, ...] = ()
    resolved_checkin_message_ids: tuple[int, ...] = ()
    failed_rotation_ids: tuple[UUID, ...] = ()
    unresolved_playtime_conflict_rotation_ids: tuple[UUID, ...] = ()
    effect_result: EffectDispatchResult | None = None

    @property
    def has_failures(self) -> bool:
        """Returns True when recovery had rotation, conflict, or effect-dispatch failures."""
        return bool(
            self.failed_rotation_ids
            or self.unresolved_playtime_conflict_rotation_ids
            or (self.effect_result is not None and not self.effect_result.ok)
        )


@dataclass(frozen=True, slots=True)
class RotationHistoryPruneSummary:
    """Summary of cutoffs used and row counts removed by historical rotation pruning."""

    pruned_at_utc: datetime
    blocks_before_utc: datetime
    checkins_before_utc: datetime
    fills_before_utc: datetime
    opt_outs_before_utc: datetime
    playtime_sessions_before_utc: datetime
    result: RotationPruneResult

    @property
    def total_deleted(self) -> int:
        """Returns the total number of historical rows deleted across all five tables."""
        return (
            self.result.deleted_blocks_count
            + self.result.deleted_checkins_count
            + self.result.deleted_fill_requests_count
            + self.result.deleted_opt_outs_count
            + self.result.deleted_playtime_sessions_count
        )
