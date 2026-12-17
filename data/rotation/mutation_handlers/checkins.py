from datetime import datetime

from data.common.types import SnowflakeInput, UUIDInput
from data.rotation.constants import RotationStatus
from data.rotation.executors import checkins as checkin_executors
from data.rotation.mutation_handlers.common import (
    LockedRotationContext,
    require_rotation_status,
    run_locked_rotation_tx,
    touch_and_reload_rotation,
)
from data.rotation.types import (
    AutoVacateUnconfirmedNoShowResult,
    ConfirmShiftCheckinResult,
    DeclineShiftCheckinResult,
    MarkShiftCheckinPingedResult,
)
from data.rotation.validators import (
    AutoVacateUnconfirmedNoShowInput,
    ConfirmShiftCheckinInput,
    DeclineShiftCheckinInput,
    MarkShiftCheckinPingedInput,
)


async def handle_mark_shift_checkin_pinged(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    shift_id: UUIDInput,
    checkin_message_id: SnowflakeInput,
    curr_time: datetime,
) -> MarkShiftCheckinPingedResult | None:
    """Validates inputs and transitions a `pending` shift to `pinged` under a rotation lock."""
    params = MarkShiftCheckinPingedInput(
        rotation_id=rotation_id,
        server_id=server_id,
        shift_id=shift_id,
        checkin_message_id=checkin_message_id,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> MarkShiftCheckinPingedResult | None:
        require_rotation_status(rotation=ctx.rotation, expected_status=RotationStatus.RUNNING)
        shift = await checkin_executors.mark_shift_checkin_pinged(
            session=ctx.session,
            rotation_id=params.rotation_id,
            shift_id=params.shift_id,
            checkin_message_id=params.checkin_message_id,
            curr_time=params.curr_time,
        )
        # Detach the flushed ORM row before expire_all() runs during rotation reload.
        ctx.session.expunge(shift)
        reloaded = await touch_and_reload_rotation(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
        )
        return MarkShiftCheckinPingedResult(rotation=reloaded, shift=shift)

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_confirm_shift_checkin(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    shift_id: UUIDInput,
    user_id: SnowflakeInput,
    curr_time: datetime,
) -> ConfirmShiftCheckinResult | None:
    """Validates inputs and confirms a `pinged` handover check-in under a rotation lock."""
    params = ConfirmShiftCheckinInput(
        rotation_id=rotation_id,
        server_id=server_id,
        shift_id=shift_id,
        user_id=user_id,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> ConfirmShiftCheckinResult | None:
        require_rotation_status(rotation=ctx.rotation, expected_status=RotationStatus.RUNNING)
        shift, checkin_message_id = await checkin_executors.confirm_shift_checkin(
            session=ctx.session,
            rotation_id=params.rotation_id,
            shift_id=params.shift_id,
            user_id=params.user_id,
            curr_time=params.curr_time,
        )
        # Detach the flushed ORM row before expire_all() runs during rotation reload.
        ctx.session.expunge(shift)
        reloaded = await touch_and_reload_rotation(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
        )
        return ConfirmShiftCheckinResult(
            rotation=reloaded,
            shift=shift,
            checkin_message_id=checkin_message_id,
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_decline_shift_checkin(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    shift_id: UUIDInput,
    user_id: SnowflakeInput,
    curr_time: datetime,
) -> DeclineShiftCheckinResult | None:
    """Validates inputs and declines a `pinged` handover check-in under a rotation lock."""
    params = DeclineShiftCheckinInput(
        rotation_id=rotation_id,
        server_id=server_id,
        shift_id=shift_id,
        user_id=user_id,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> DeclineShiftCheckinResult | None:
        require_rotation_status(rotation=ctx.rotation, expected_status=RotationStatus.RUNNING)
        declined = await checkin_executors.decline_shift_checkin(
            session=ctx.session,
            rotation_id=params.rotation_id,
            shift_id=params.shift_id,
            user_id=params.user_id,
            curr_time=params.curr_time,
        )
        reloaded = await touch_and_reload_rotation(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
        )
        return DeclineShiftCheckinResult(
            rotation=reloaded,
            slot_id=declined.slot_id,
            user_id=params.user_id,
            chain_start_utc=declined.chain_start_utc,
            chain_end_utc=declined.chain_end_utc,
            deleted_shift_ids=declined.deleted_shift_ids,
            checkin_message_id=declined.checkin_message_id,
            superseded_checkin_message_ids=declined.superseded_checkin_message_ids,
            cancelled_fill_prompt_message_ids=declined.cancelled_fill_prompt_message_ids,
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_auto_vacate_unconfirmed_noshow(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    shift_id: UUIDInput,
    curr_time: datetime,
) -> AutoVacateUnconfirmedNoShowResult | None:
    """Validates inputs and auto-vacates an unconfirmed `seeking_fill` shift at T+15m."""
    params = AutoVacateUnconfirmedNoShowInput(
        rotation_id=rotation_id,
        server_id=server_id,
        shift_id=shift_id,
        curr_time=curr_time,
    )

    async def _operation(ctx: LockedRotationContext) -> AutoVacateUnconfirmedNoShowResult | None:
        require_rotation_status(rotation=ctx.rotation, expected_status=RotationStatus.RUNNING)
        slot_id, user_id, fill_request = await checkin_executors.auto_vacate_unconfirmed_noshow(
            session=ctx.session,
            rotation_id=params.rotation_id,
            shift_id=params.shift_id,
            curr_time=params.curr_time,
        )
        # Detach the flushed ORM row before expire_all() runs during rotation reload.
        ctx.session.expunge(fill_request)
        reloaded = await touch_and_reload_rotation(
            session=ctx.session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
            curr_time=params.curr_time,
        )
        return AutoVacateUnconfirmedNoShowResult(
            rotation=reloaded,
            shift_id=params.shift_id,
            slot_id=slot_id,
            user_id=user_id,
            fill_request=fill_request,
        )

    return await run_locked_rotation_tx(
        rotation_id=params.rotation_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )
