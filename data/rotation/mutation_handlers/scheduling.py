from collections.abc import Iterable
from datetime import datetime

from sqlalchemy.exc import IntegrityError

from data.client import ClientCacheScope
from data.common.errors import (
    RotationNoSlotsError,
    RotationShiftConflictError,
    RotationStatusConflictError,
    get_pg_constraint_name,
    is_exclusion_violation,
)
from data.common.types import SnowflakeInput, UUIDInput
from data.rotation.cache import set_cached_rotation_status
from data.rotation.constants import RotationStatus
from data.rotation.executors import common as common_executors
from data.rotation.executors import scheduling as scheduling_executors
from data.rotation.mutation_handlers.common import (
    LockedRotationContext,
    reload_rotation_after_write,
    run_locked_rotation_tx,
)
from data.rotation.types import (
    RotationShiftEndUpdate,
    RotationShiftWrite,
    StartRotationResult,
    StopRotationResult,
    SyncRotationShiftsResult,
)
from data.rotation.validators import (
    StartRotationInput,
    StopRotationInput,
    SyncRotationShiftsInput,
)


def _translate_shift_exclusion_error(*, err: IntegrityError) -> RotationShiftConflictError | None:
    """Translates PostgreSQL `23P01` exclusion violations on `rotation_shifts` into `RotationShiftConflictError`."""
    if not is_exclusion_violation(exc=err):
        return None
    return RotationShiftConflictError(constraint_name=get_pg_constraint_name(exc=err))


async def handle_sync_rotation_shifts(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    curr_time: datetime,
    horizon_end_utc: datetime | None = None,
    delete_shift_ids: Iterable[UUIDInput] = (),
    end_updates: Iterable[RotationShiftEndUpdate] = (),
    new_shifts: Iterable[RotationShiftWrite] = (),
) -> SyncRotationShiftsResult | None:
    """Applies a GiST-safe shift diff and optional horizon update to a running rotation."""
    params = SyncRotationShiftsInput(
        rotation_id=rotation_id,
        server_id=server_id,
        curr_time=curr_time,
        horizon_end_utc=horizon_end_utc,
        delete_shift_ids=delete_shift_ids,
        end_updates=end_updates,
        new_shifts=new_shifts,
    )

    async def _operation(ctx: LockedRotationContext) -> SyncRotationShiftsResult:
        if ctx.rotation.status is not RotationStatus.RUNNING:
            raise RotationStatusConflictError(
                current_status=ctx.rotation.status,
                expected_status=RotationStatus.RUNNING,
            )

        try:
            deleted_count, updated_count, inserted_shifts = await scheduling_executors.apply_rotation_shift_diff(
                session=ctx.session,
                rotation_id=params.rotation_id,
                server_id=params.server_id,
                curr_time=params.curr_time,
                delete_shift_ids=params.delete_shift_ids,
                end_updates=params.end_updates,
                new_shifts=params.new_shifts,
            )
        except IntegrityError as err:
            translated = _translate_shift_exclusion_error(err=err)
            if translated is not None:
                raise translated from err
            raise

        if params.horizon_end_utc is not None:
            await scheduling_executors.update_rotation_lifecycle_state(
                session=ctx.session,
                rotation_id=params.rotation_id,
                curr_time=params.curr_time,
                horizon_end_utc=params.horizon_end_utc,
                touch_party=True,
            )
        else:
            await common_executors.touch_rotation_updated_at(
                session=ctx.session,
                rotation_id=params.rotation_id,
                curr_time=params.curr_time,
                touch_party=True,
            )

        refreshed = await reload_rotation_after_write(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
        )
        return SyncRotationShiftsResult(
            rotation=refreshed,
            deleted_count=deleted_count,
            updated_count=updated_count,
            inserted_shifts=tuple(inserted_shifts),
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_start_rotation_schedule(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    started_at: datetime,
    horizon_end_utc: datetime,
    new_shifts: Iterable[RotationShiftWrite] = (),
) -> StartRotationResult | None:
    """Starts a stopped rotation atomically, resets pre-start seeds, and writes initial shifts."""
    params = StartRotationInput(
        rotation_id=rotation_id,
        server_id=server_id,
        started_at=started_at,
        horizon_end_utc=horizon_end_utc,
        new_shifts=new_shifts,
    )

    async def _operation(ctx: LockedRotationContext) -> StartRotationResult:
        # Step 1: Guard lifecycle state and ensure at least one slot exists before writing shifts.
        if ctx.rotation.status is not RotationStatus.STOPPED:
            raise RotationStatusConflictError(
                current_status=ctx.rotation.status,
                expected_status=RotationStatus.STOPPED,
            )

        total_slots = sum(len(team.slots) for team in ctx.rotation.teams)
        if total_slots < 1:
            raise RotationNoSlotsError()

        # Step 2: Unconditionally clear all pre-start seeds so skipped seeds never leak across cycles.
        cleared_seed_slot_ids = await scheduling_executors.clear_all_rotation_slot_seeds(
            session=ctx.session,
            rotation_id=params.rotation_id,
            curr_time=params.started_at,
        )

        # Step 3: Remove any stray future shifts >= started_at and flush before inserting new shifts.
        deleted_stray = await scheduling_executors.delete_rotation_shifts_from(
            session=ctx.session,
            rotation_id=params.rotation_id,
            from_utc=params.started_at,
        )
        if deleted_stray > 0:
            await ctx.session.flush()

        try:
            _, _, inserted_shifts = await scheduling_executors.apply_rotation_shift_diff(
                session=ctx.session,
                rotation_id=params.rotation_id,
                server_id=params.server_id,
                curr_time=params.started_at,
                new_shifts=params.new_shifts,
            )
        except IntegrityError as err:
            translated = _translate_shift_exclusion_error(err=err)
            if translated is not None:
                raise translated from err
            raise

        # Step 4: Flip rotation status to running and record start/horizon timestamps.
        await scheduling_executors.update_rotation_lifecycle_state(
            session=ctx.session,
            rotation_id=params.rotation_id,
            curr_time=params.started_at,
            status=RotationStatus.RUNNING,
            started_at=params.started_at,
            horizon_end_utc=params.horizon_end_utc,
            sticky_message_id=None,
            touch_party=True,
        )

        refreshed = await reload_rotation_after_write(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
        )
        return StartRotationResult(
            rotation=refreshed,
            cleared_seed_slot_ids=tuple(cleared_seed_slot_ids),
            inserted_shifts=tuple(inserted_shifts),
        )

    def _on_commit(result: StartRotationResult | None, scope: ClientCacheScope) -> None:
        if result is not None:
            set_cached_rotation_status(
                server_id=params.server_id,
                rotation_id=params.rotation_id,
                status=RotationStatus.RUNNING,
                scope=scope,
            )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.started_at,
        operation=_operation,
        channel_cache_on_commit=_on_commit,
    )


async def handle_stop_rotation_schedule(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    curr_time: datetime,
    allow_already_stopped: bool = False,
) -> StopRotationResult | None:
    """Stops a running rotation atomically, truncating active shifts and cleaning up future/fill/opt-out state."""
    params = StopRotationInput(
        rotation_id=rotation_id,
        server_id=server_id,
        curr_time=curr_time,
        allow_already_stopped=allow_already_stopped,
    )

    async def _operation(ctx: LockedRotationContext) -> StopRotationResult:
        if ctx.rotation.status is RotationStatus.STOPPED:
            if not params.allow_already_stopped:
                raise RotationStatusConflictError(
                    current_status=ctx.rotation.status,
                    expected_status=RotationStatus.RUNNING,
                )
            return StopRotationResult(
                rotation=ctx.rotation,
                was_running=False,
                previous_sticky_message_id=ctx.rotation.sticky_message_id,
            )

        previous_sticky_message_id = ctx.rotation.sticky_message_id

        # Cancel active fill requests before deleting upcoming shifts so ON DELETE SET NULL(shift_id)
        # cannot leave stale active requests behind.
        cancelled_fill_request_ids = await scheduling_executors.cancel_active_fill_requests_for_rotation(
            session=ctx.session,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
        )

        # Truncate active shifts at curr_time (keeping < curr_time history) and delete upcoming shifts.
        truncated_count, deleted_future_count = await scheduling_executors.truncate_and_delete_shifts_on_stop(
            session=ctx.session,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
        )

        # Remove rotation-scoped opt-out windows since the active schedule cycle has ended.
        deleted_opt_out_count = await scheduling_executors.delete_opt_outs_for_rotation(
            session=ctx.session,
            rotation_id=params.rotation_id,
        )

        await scheduling_executors.update_rotation_lifecycle_state(
            session=ctx.session,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
            status=RotationStatus.STOPPED,
            horizon_end_utc=None,
            sticky_message_id=None,
            touch_party=True,
        )

        refreshed = await reload_rotation_after_write(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
        )
        return StopRotationResult(
            rotation=refreshed,
            was_running=True,
            truncated_shift_count=truncated_count,
            deleted_future_shift_count=deleted_future_count,
            cancelled_fill_request_ids=tuple(cancelled_fill_request_ids),
            deleted_opt_out_count=deleted_opt_out_count,
            previous_sticky_message_id=previous_sticky_message_id,
        )

    def _on_commit(result: StopRotationResult | None, scope: ClientCacheScope) -> None:
        if result is not None:
            set_cached_rotation_status(
                server_id=params.server_id,
                rotation_id=params.rotation_id,
                status=RotationStatus.STOPPED,
                scope=scope,
            )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
        channel_cache_on_commit=_on_commit,
    )
