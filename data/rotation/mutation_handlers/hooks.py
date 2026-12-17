from collections.abc import Iterable
from datetime import datetime

from data.common.types import SnowflakeInput, UUIDInput
from data.rotation.executors import roster as roster_executors
from data.rotation.mutation_handlers.common import (
    LockedRotationContext,
    run_locked_rotation_tx,
    touch_and_reload_rotation,
)
from data.rotation.types import VacateRotationShiftsForUsersResult
from data.rotation.validators import VacateRotationShiftsForUsersInput


async def handle_vacate_rotation_shifts_for_users(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    user_ids: Iterable[SnowflakeInput],
    curr_time: datetime,
) -> VacateRotationShiftsForUsersResult | None:
    """Atomically vacates active and upcoming shifts for one or more users in a rotation."""
    params = VacateRotationShiftsForUsersInput(
        rotation_id=rotation_id,
        server_id=server_id,
        user_ids=user_ids,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> VacateRotationShiftsForUsersResult:
        # Phase 1: Truncate active shifts and delete upcoming shifts for all target users in batch.
        vacated_shifts = await roster_executors.vacate_rotation_shifts_for_users(
            session=ctx.session,
            rotation_id=params.rotation_id,
            user_ids=params.user_ids,
            curr_time=params.curr_time,
        )

        # Phase 2: Short-circuit without writing updated_at or reloading if nothing was vacated.
        if not vacated_shifts:
            return VacateRotationShiftsForUsersResult(
                rotation=ctx.rotation,
                vacated_shifts=(),
            )

        # Phase 3: Touch timestamps and reload the rotation graph.
        refreshed = await touch_and_reload_rotation(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
            touch_party=True,
        )
        return VacateRotationShiftsForUsersResult(
            rotation=refreshed,
            vacated_shifts=tuple(vacated_shifts),
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )
