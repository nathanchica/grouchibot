"""Thin repository, Unit-of-Work, and channel-cache protocols for rotation v2.

Repositories expose composable persistence operations returning frozen DTOs;
domain policies, capacity limits, and post-commit effects live in `services/rotation_v2/`.
"""

from collections.abc import Awaitable, Callable
from datetime import datetime
from types import TracebackType
from typing import Literal, Protocol, Self
from uuid import UUID

from data.client import DbLifecycleState
from data.rotation_v2.constants import RotationPlaytimeEndReason, RotationStatus
from data.rotation_v2.types import (
    CachedRotationChannelBinding,
    NextWakeDescriptor,
    RosterBatchResult,
    RotationBlockRecord,
    RotationCheckinRecord,
    RotationFillRequestRecord,
    RotationLeaderRecord,
    RotationListPage,
    RotationMemberRecord,
    RotationMembersPage,
    RotationOptOutRecord,
    RotationPlaytimeSessionRecord,
    RotationPlaytimeTotalRecord,
    RotationPruneResult,
    RotationRecord,
    RotationSchedulingSnapshot,
    RotationSlotAutocompleteEntry,
    RotationSlotRecord,
    RotationSummary,
    RotationTeamAutocompleteEntry,
    RotationTeamRecord,
    RunningRotationRef,
    ServerRotationMemberRef,
    UserRotationMembershipRef,
)
from data.rotation_v2.validators import (
    CloseFillRequestInput,
    ClosePlaytimeSessionInput,
    CreateCheckinInput,
    CreateFillRequestInput,
    CreateRotationInput,
    CreateSlotInput,
    CreateTeamInput,
    DeleteBlocksFromInput,
    DeleteBlocksInput,
    DeleteOptOutsInput,
    DeleteUserBlocksFromInput,
    GetBlocksInput,
    GetRollingPlaytimeInput,
    GetRotationInput,
    GetSchedulingSnapshotInput,
    ListRotationMembersInput,
    ListRotationsInput,
    PruneHistoryInput,
    RecordOptOutsInput,
    RenameSlotInput,
    RenameTeamInput,
    ResolveCheckinInput,
    RosterUsersInput,
    SearchSlotsInput,
    SearchTeamsInput,
    SetRotationHorizonInput,
    SetRotationStatusInput,
    SetSlotPrioritiesInput,
    SetSlotSeedInput,
    StartPlaytimeSessionInput,
    UpdateBlocksStateInput,
    UpdateFillRequestProgressInput,
    UpdateRotationInput,
    UpsertBlocksInput,
)


class RotationRepository(Protocol):
    """Thin CRUD, locking, and lifecycle-column persistence for rotation records."""

    async def get(self, payload: GetRotationInput) -> RotationRecord | None: ...

    async def lock_for_update(self, *, server_id: int, rotation_id: UUID) -> RotationRecord | None:
        """Acquires a row-level lock (`SELECT ... FOR UPDATE`) on the rotation within the active transaction."""
        ...

    async def get_summary(
        self,
        *,
        server_id: int,
        rotation_id: UUID,
        member_user_id: int | None = None,
        as_of_utc: datetime | None = None,
    ) -> RotationSummary | None: ...

    async def list_page(self, payload: ListRotationsInput) -> RotationListPage: ...

    async def list_running(self, *, server_id: int | None = None) -> tuple[RunningRotationRef, ...]: ...

    async def list_channel_bindings(
        self,
        *,
        server_id: int | None = None,
    ) -> tuple[CachedRotationChannelBinding, ...]:
        """Returns both running and stopped channel bindings for startup warmup or per-server cache reloads."""
        ...

    async def create(self, payload: CreateRotationInput) -> RotationRecord: ...

    async def update(self, payload: UpdateRotationInput) -> RotationRecord: ...

    async def delete(self, *, server_id: int, rotation_id: UUID) -> RotationRecord:
        """Deletes a rotation after callers close or delete any active playtime sessions on its slots.

        PostgreSQL cascades `rotation_slots -> ON DELETE SET NULL (slot_id)` before cascading
        `rotations -> DELETE` on `rotation_playtime_sessions`, which would otherwise trip
        `ck_rotation_playtime_sessions_active_session_has_slot`.
        """
        ...

    async def set_status(self, payload: SetRotationStatusInput) -> RotationRecord:
        """Persists `status`, `horizon_end_utc`, and `started_at` verbatim (passing `started_at=None` clears it)."""
        ...

    async def set_horizon_end_utc(self, payload: SetRotationHorizonInput) -> RotationRecord: ...

    async def set_sticky_message_id(
        self,
        *,
        server_id: int,
        rotation_id: UUID,
        sticky_message_id: int | None,
        curr_time: datetime,
    ) -> RotationRecord: ...


class RotationRosterRepository(Protocol):
    """Persistence for rotation leaders and playing roster members."""

    async def count_leaders(self, *, rotation_id: UUID) -> int: ...

    async def list_leaders(self, *, rotation_id: UUID) -> tuple[RotationLeaderRecord, ...]: ...

    async def add_leaders(self, payload: RosterUsersInput) -> RosterBatchResult: ...

    async def remove_leaders(self, payload: RosterUsersInput) -> RosterBatchResult: ...

    async def count_members(self, *, rotation_id: UUID) -> int: ...

    async def list_members_page(self, payload: ListRotationMembersInput) -> RotationMembersPage: ...

    async def list_all_members(self, *, rotation_id: UUID) -> tuple[RotationMemberRecord, ...]: ...

    async def add_members(self, payload: RosterUsersInput) -> RosterBatchResult: ...

    async def remove_member(self, *, server_id: int, rotation_id: UUID, user_id: int) -> bool:
        """Deletes one roster member row (FK cascades slot priorities) and returns True if deleted."""
        ...

    async def list_user_memberships(
        self,
        *,
        user_id: int,
        curr_time: datetime,
        server_id: int | None = None,
    ) -> tuple[UserRotationMembershipRef, ...]: ...

    async def list_server_roster_members(
        self,
        *,
        server_id: int,
    ) -> tuple[ServerRotationMemberRef, ...]: ...

    async def list_server_running_block_holders(
        self,
        *,
        server_id: int,
        curr_time: datetime,
    ) -> tuple[tuple[UUID, int], ...]: ...


class RotationStructureRepository(Protocol):
    """Persistence for teams, map slots, priority lists, and pre-start seeds."""

    async def count_teams(self, *, rotation_id: UUID) -> int: ...

    async def count_slots(self, *, rotation_id: UUID, team_id: UUID | None = None) -> int: ...

    async def list_teams(self, *, server_id: int, rotation_id: UUID) -> tuple[RotationTeamRecord, ...]: ...

    async def list_slots(
        self,
        *,
        server_id: int,
        rotation_id: UUID,
        team_id: UUID | None = None,
    ) -> tuple[RotationSlotRecord, ...]: ...

    async def get_slot(self, *, server_id: int, rotation_id: UUID, slot_id: UUID) -> RotationSlotRecord | None: ...

    async def search_teams(self, payload: SearchTeamsInput) -> tuple[RotationTeamAutocompleteEntry, ...]: ...

    async def search_slots(self, payload: SearchSlotsInput) -> tuple[RotationSlotAutocompleteEntry, ...]: ...

    async def create_team(self, payload: CreateTeamInput) -> RotationTeamRecord: ...

    async def rename_team(self, payload: RenameTeamInput) -> RotationTeamRecord: ...

    async def delete_team(self, *, server_id: int, rotation_id: UUID, team_id: UUID) -> int:
        """Deletes a team and returns the number of slots removed with it.

        Callers must close or delete any active playtime sessions on the team's slots first so
        `ON DELETE SET NULL (slot_id)` does not violate `ck_rotation_playtime_sessions_active_session_has_slot`.
        """
        ...

    async def create_slot(self, payload: CreateSlotInput) -> RotationSlotRecord: ...

    async def rename_slot(self, payload: RenameSlotInput) -> RotationSlotRecord: ...

    async def delete_slot(self, *, server_id: int, rotation_id: UUID, slot_id: UUID) -> RotationSlotRecord:
        """Deletes a slot after callers close or delete any active playtime session on it.

        Leaving an active session open causes `ON DELETE SET NULL (slot_id)` to violate
        `ck_rotation_playtime_sessions_active_session_has_slot`.
        """
        ...

    async def set_slot_priorities(self, payload: SetSlotPrioritiesInput) -> tuple[int, ...]: ...

    async def set_slot_seed(self, payload: SetSlotSeedInput) -> RotationSlotRecord: ...

    async def clear_slot_seed(
        self,
        *,
        server_id: int,
        rotation_id: UUID,
        slot_id: UUID,
        curr_time: datetime,
    ) -> bool: ...

    async def clear_all_seeds(
        self,
        *,
        server_id: int,
        rotation_id: UUID,
        curr_time: datetime,
    ) -> tuple[UUID, ...]: ...

    async def clear_user_seeds(
        self,
        *,
        server_id: int,
        rotation_id: UUID,
        user_id: int,
        curr_time: datetime,
    ) -> tuple[UUID, ...]: ...


class RotationScheduleRepository(Protocol):
    """Persistence for discrete 30-minute blocks and per-block player opt-outs."""

    async def get_blocks(self, payload: GetBlocksInput) -> tuple[RotationBlockRecord, ...]: ...

    async def get_user_server_blocks(
        self,
        *,
        server_id: int,
        user_id: int,
        start_utc: datetime,
        end_utc: datetime,
    ) -> tuple[RotationBlockRecord, ...]: ...

    async def get_scheduling_snapshot(self, payload: GetSchedulingSnapshotInput) -> RotationSchedulingSnapshot:
        """Loads scheduling state for the lookback/horizon block window and 7-day playtime as of `as_of_utc`."""
        ...

    async def upsert_blocks(self, payload: UpsertBlocksInput) -> tuple[RotationBlockRecord, ...]: ...

    async def delete_blocks(self, payload: DeleteBlocksInput) -> tuple[RotationBlockRecord, ...]: ...

    async def delete_blocks_from(self, payload: DeleteBlocksFromInput) -> int:
        """Deletes all blocks at or after `from_utc` (pass `floor_30m(ts=curr_time)` on stop) and returns row count."""
        ...

    async def delete_user_blocks_from(self, payload: DeleteUserBlocksFromInput) -> tuple[RotationBlockRecord, ...]: ...

    async def update_blocks_state(self, payload: UpdateBlocksStateInput) -> tuple[RotationBlockRecord, ...]: ...

    async def list_opt_outs(
        self,
        *,
        rotation_id: UUID,
        start_utc: datetime,
        end_utc: datetime,
        user_id: int | None = None,
    ) -> tuple[RotationOptOutRecord, ...]: ...

    async def record_opt_outs(self, payload: RecordOptOutsInput) -> int: ...

    async def delete_opt_outs(self, payload: DeleteOptOutsInput) -> int:
        """Clears opt-outs matching the payload's blocks and optional reason filter, returning row count."""
        ...


class RotationCheckinRepository(Protocol):
    """Persistence for 2-stage shift check-in prompts."""

    async def get(self, *, checkin_id: UUID) -> RotationCheckinRecord | None: ...

    async def list_due_deadlines(self, *, as_of_utc: datetime) -> tuple[RotationCheckinRecord, ...]: ...

    async def list_active_for_rotation(self, *, rotation_id: UUID) -> tuple[RotationCheckinRecord, ...]: ...

    async def create(self, payload: CreateCheckinInput) -> RotationCheckinRecord: ...

    async def set_message_id(
        self,
        *,
        checkin_id: UUID,
        message_id: int | None,
        curr_time: datetime,
    ) -> RotationCheckinRecord:
        """Records or clears the Discord message ID on an active `pinged` check-in.

        Already-terminal rows are returned unchanged.
        """
        ...

    async def resolve(self, payload: ResolveCheckinInput) -> RotationCheckinRecord:
        """Atomically resolves a `pinged` check-in to a terminal status.

        Already-terminal rows are returned unchanged. Callers that need to know whether
        this call performed the transition must serialize under `lock_for_update` and check
        the prior status before resolving.
        """
        ...

    async def cancel_all_for_rotation(self, *, rotation_id: UUID, resolved_at: datetime) -> tuple[UUID, ...]: ...


class RotationFillRequestRepository(Protocol):
    """Persistence for Needs Cover and OPEN gap fill searches."""

    async def get(self, *, fill_request_id: UUID) -> RotationFillRequestRecord | None: ...

    async def list_active_for_rotation(self, *, rotation_id: UUID) -> tuple[RotationFillRequestRecord, ...]: ...

    async def list_due_pings(self, *, as_of_utc: datetime) -> tuple[RotationFillRequestRecord, ...]: ...

    async def list_due_rollovers(self, *, as_of_utc: datetime) -> tuple[RotationFillRequestRecord, ...]:
        """Lists active fill requests whose `current_target_block_utc` has rolled past `as_of_utc`."""
        ...

    async def list_expired_active(self, *, as_of_utc: datetime) -> tuple[RotationFillRequestRecord, ...]: ...

    async def create(self, payload: CreateFillRequestInput) -> RotationFillRequestRecord:
        """Creates an active fill request.

        Implementations raise `RotationFillRequestConflictError` on overlapping active
        `[gap_start_utc, gap_end_utc)` ranges (`excl_rotation_fill_requests_active_slot_gap`,
        SQLSTATE `23P01`) or duplicate active holder-backed searches
        (`uq_rotation_fill_requests_active_slot_holder`, SQLSTATE `23505`).
        """
        ...

    async def update_progress(self, payload: UpdateFillRequestProgressInput) -> RotationFillRequestRecord: ...

    async def close(self, payload: CloseFillRequestInput) -> RotationFillRequestRecord:
        """Atomically closes an active fill request without overwriting terminal rows.

        Already-terminal rows are returned unchanged. Callers that need to know whether
        this call performed the transition must serialize under `lock_for_update` and check
        the prior status before closing.
        """
        ...

    async def cancel_all_for_rotation(self, *, rotation_id: UUID, curr_time: datetime) -> tuple[UUID, ...]: ...


class RotationPlaytimeRepository(Protocol):
    """Persistence for second-level active playtime sessions and permanent totals."""

    async def get_active_for_slot(self, *, slot_id: UUID) -> RotationPlaytimeSessionRecord | None: ...

    async def get_active_for_user(
        self,
        *,
        server_id: int,
        user_id: int,
    ) -> RotationPlaytimeSessionRecord | None: ...

    async def list_active_for_rotation(self, *, rotation_id: UUID) -> tuple[RotationPlaytimeSessionRecord, ...]:
        """Lists all open playtime sessions in a rotation to avoid per-slot queries at boundaries."""
        ...

    async def start_session(self, payload: StartPlaytimeSessionInput) -> RotationPlaytimeSessionRecord: ...

    async def close_session(self, payload: ClosePlaytimeSessionInput) -> RotationPlaytimeSessionRecord: ...

    async def close_all_for_rotation(
        self,
        *,
        rotation_id: UUID,
        ended_at: datetime,
        end_reason: RotationPlaytimeEndReason,
    ) -> tuple[RotationPlaytimeSessionRecord, ...]: ...

    async def get_rolling_seconds(self, payload: GetRollingPlaytimeInput) -> dict[int, int]: ...

    async def get_totals(
        self,
        *,
        rotation_id: UUID,
        user_ids: tuple[int, ...] | None = None,
    ) -> tuple[RotationPlaytimeTotalRecord, ...]: ...


class RotationSchedulerWakeRepository(Protocol):
    """Read and pruning helpers supporting the background rotation scheduler."""

    async def get_next_wake(self, *, as_of_utc: datetime) -> NextWakeDescriptor | None: ...

    async def prune_history(self, payload: PruneHistoryInput) -> RotationPruneResult: ...


class RotationUnitOfWork(Protocol):
    """Async transactional boundary grouping all rotation v2 repositories."""

    async def __aenter__(self) -> Self: ...

    async def __aexit__(  # noqa: PLR0917
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...

    @property
    def is_committed(self) -> bool:
        """Returns True after `commit()` has succeeded for the active transaction."""
        ...

    @property
    def rotations(self) -> RotationRepository: ...

    @property
    def roster(self) -> RotationRosterRepository: ...

    @property
    def structure(self) -> RotationStructureRepository: ...

    @property
    def schedule(self) -> RotationScheduleRepository: ...

    @property
    def checkins(self) -> RotationCheckinRepository: ...

    @property
    def fills(self) -> RotationFillRequestRepository: ...

    @property
    def playtime(self) -> RotationPlaytimeRepository: ...

    @property
    def wakes(self) -> RotationSchedulerWakeRepository: ...


type ChannelBindingsLoader = Callable[[], Awaitable[tuple[CachedRotationChannelBinding, ...]]]
type RotationUnitOfWorkFactory = Callable[[], RotationUnitOfWork]


class RotationChannelCacheProtocol(Protocol):
    """In-memory cache interface strictly for DB-backed channel-to-rotation bindings."""

    def is_loaded(self) -> bool: ...

    def lookup_binding(
        self,
        *,
        server_id: int,
        channel_id: int,
    ) -> tuple[Literal[True], CachedRotationChannelBinding | None] | tuple[Literal[False], None]:
        """Returns `(True, binding_or_none)` when cached, or `(False, None)` on miss."""
        ...

    def peek_binding(self, *, server_id: int, channel_id: int) -> CachedRotationChannelBinding | None: ...

    def peek_server_bindings(self, *, server_id: int) -> dict[int, CachedRotationChannelBinding] | None: ...

    def put_binding(
        self,
        binding: CachedRotationChannelBinding,
        *,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> bool:
        """Updates an already-cached clean server map with `binding` (no-op on uncached/dirty servers).

        Evicts any prior channel entry for the same `rotation_id` on channel moves.
        """
        ...

    def put_server_bindings(
        self,
        *,
        server_id: int,
        bindings: tuple[CachedRotationChannelBinding, ...],
        lifecycle_state: DbLifecycleState | None = None,
    ) -> bool:
        """Replaces the authoritative binding map for `server_id` (passing `()` negatively caches an empty server)."""
        ...

    def set_status(
        self,
        *,
        server_id: int,
        rotation_id: UUID,
        status: RotationStatus,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> bool:
        """Updates status when `server_id` is clean/cached; invalidates the server map if `rotation_id` is missing."""
        ...

    def delete_binding(
        self,
        *,
        server_id: int,
        rotation_id: UUID | None = None,
        channel_id: int | None = None,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> bool:
        """Removes matching bindings from an already-cached clean server map (no-op on uncached/dirty servers).

        When both `rotation_id` and `channel_id` are supplied and either disagrees with the cached
        mapping (channel bound to another rotation, or rotation mapped under another channel),
        invalidates the server map instead of partially mutating it.

        Implementations must raise `ValueError` when both `rotation_id` and `channel_id` are `None`.
        """
        ...

    def invalidate_server(
        self,
        *,
        server_id: int,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> bool: ...

    def clear(self, *, lifecycle_state: DbLifecycleState | None = None) -> bool: ...

    async def load_all(self, *, loader: ChannelBindingsLoader | None = None) -> int: ...

    async def get_or_load_server_bindings(
        self,
        *,
        server_id: int,
        loader: ChannelBindingsLoader | None = None,
    ) -> dict[int, CachedRotationChannelBinding]:
        """Returns `{channel_id: binding}` for `server_id`, invoking `loader` only on cache miss."""
        ...

    async def get_or_load_binding(
        self,
        *,
        server_id: int,
        channel_id: int,
        loader: ChannelBindingsLoader | None = None,
    ) -> CachedRotationChannelBinding | None:
        """Returns the cached binding for `(server_id, channel_id)`, loading the server map on miss."""
        ...

    async def run_mutation[R](
        self,
        *,
        server_id: int,
        operation: Callable[[RotationUnitOfWork], Awaitable[R]],
        on_commit: Callable[[R, DbLifecycleState], object],
        idempotent: bool = False,
        operation_name: str | None = None,
        on_ambiguous_error: Callable[[DbLifecycleState], object] | None = None,
        uow_factory: RotationUnitOfWorkFactory | None = None,
    ) -> R:
        """Serializes a `server_id` UoW mutation under the server lock and applies or invalidates on exit.

        `on_commit` runs only when the returning attempt committed; an uncommitted return after an
        earlier committed or ambiguous retry attempt invalidates the server cache and invokes
        `on_ambiguous_error`.
        """
        ...
