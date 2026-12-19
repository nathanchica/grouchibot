from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from data.common.retry import run_transaction
from data.common.types import SnowflakeInput, UUIDInput
from data.common.validators import CurrTimeInput
from data.rotation.executors import scheduler as scheduler_executors
from data.rotation.types import RotationHistoricalPruneResult, RotationStartupCatchUpResult
from data.rotation.validators import UpdateRotationStickyMessageInput


async def handle_run_rotation_startup_catch_up(
    *,
    curr_time: datetime,
) -> RotationStartupCatchUpResult:
    """Expires past-due active fill requests and flips missed pending check-ins to `not_required`."""
    params = CurrTimeInput(curr_time=curr_time)

    async def _write(session: AsyncSession) -> RotationStartupCatchUpResult:
        # Step 1: Expire any active fill requests whose gap already ended while the bot was offline.
        expired_fills = await scheduler_executors.expire_past_active_fill_requests(
            session=session,
            curr_time=params.curr_time,
        )
        # Step 2: Flip any pending check-ins whose shift already started to `not_required`.
        skipped_count = await scheduler_executors.mark_missed_pending_checkins_not_required(
            session=session,
            curr_time=params.curr_time,
        )
        return RotationStartupCatchUpResult(
            expired_fill_requests=tuple(expired_fills),
            skipped_pending_shift_count=skipped_count,
        )

    return await run_transaction(_write)


async def handle_prune_rotation_history(
    *,
    curr_time: datetime,
) -> RotationHistoricalPruneResult:
    """Prunes expired shifts (> 7d), terminal fill requests (> 24h), and ended opt-outs."""
    params = CurrTimeInput(curr_time=curr_time)

    async def _write(session: AsyncSession) -> RotationHistoricalPruneResult:
        return await scheduler_executors.delete_expired_rotation_history(
            session=session,
            curr_time=params.curr_time,
        )

    return await run_transaction(_write)


async def handle_update_rotation_sticky_message_id(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    sticky_message_id: SnowflakeInput | None,
    curr_time: datetime,
) -> bool:
    """Validates inputs and persists or clears `Rotation.sticky_message_id`."""
    params = UpdateRotationStickyMessageInput(
        rotation_id=rotation_id,
        server_id=server_id,
        sticky_message_id=sticky_message_id,
        curr_time=curr_time,
    )

    async def _write(session: AsyncSession) -> bool:
        return await scheduler_executors.update_rotation_sticky_message_id(
            session=session,
            rotation_id=params.rotation_id,
            server_id=params.server_id,
            sticky_message_id=params.sticky_message_id,
            curr_time=params.curr_time,
        )

    return await run_transaction(_write)
