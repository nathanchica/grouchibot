from datetime import datetime

from data.common.types import SnowflakeInput, UUIDInput
from data.rotation.mutation_handlers.checkins import (
    handle_auto_vacate_unconfirmed_noshow,
    handle_confirm_shift_checkin,
    handle_decline_shift_checkin,
    handle_mark_shift_checkin_pinged,
)
from data.rotation.types import (
    AutoVacateUnconfirmedNoShowResult,
    ConfirmShiftCheckinResult,
    DeclineShiftCheckinResult,
    MarkShiftCheckinPingedResult,
)


async def mark_shift_checkin_pinged(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    shift_id: UUIDInput,
    checkin_message_id: SnowflakeInput,
    curr_time: datetime,
) -> MarkShiftCheckinPingedResult | None:
    """Transitions a `pending` shift to `pinged` and records its check-in message ID.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        shift_id: Target shift UUID.
        checkin_message_id: Discord message ID of the posted check-in card.
        curr_time: Current UTC timestamp recorded as `checkin_pinged_at` and `updated_at`.

    Returns:
        A `MarkShiftCheckinPingedResult`, or `None` if the rotation does not exist.
    """
    return await handle_mark_shift_checkin_pinged(
        rotation_id=rotation_id,
        server_id=server_id,
        shift_id=shift_id,
        checkin_message_id=checkin_message_id,
        curr_time=curr_time,
    )


async def confirm_shift_checkin(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    shift_id: UUIDInput,
    user_id: SnowflakeInput,
    curr_time: datetime,
) -> ConfirmShiftCheckinResult | None:
    """Confirms a `pinged` handover check-in on behalf of the shift holder.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        shift_id: Target shift UUID.
        user_id: Discord user ID of the player clicking `Confirm`.
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        A `ConfirmShiftCheckinResult`, or `None` if the rotation does not exist.
    """
    return await handle_confirm_shift_checkin(
        rotation_id=rotation_id,
        server_id=server_id,
        shift_id=shift_id,
        user_id=user_id,
        curr_time=curr_time,
    )


async def decline_shift_checkin(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    shift_id: UUIDInput,
    user_id: SnowflakeInput,
    curr_time: datetime,
) -> DeclineShiftCheckinResult | None:
    """Declines a `pinged` check-in, deletes its contiguous chain, and records a `checkin_declined` opt-out.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        shift_id: Target shift UUID.
        user_id: Discord user ID of the player clicking `Can't Make It`.
        curr_time: Current UTC timestamp.

    Returns:
        A `DeclineShiftCheckinResult`, or `None` if the rotation does not exist.
    """
    return await handle_decline_shift_checkin(
        rotation_id=rotation_id,
        server_id=server_id,
        shift_id=shift_id,
        user_id=user_id,
        curr_time=curr_time,
    )


async def auto_vacate_unconfirmed_noshow(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    shift_id: UUIDInput,
    curr_time: datetime,
) -> AutoVacateUnconfirmedNoShowResult | None:
    """Auto-vacates an unconfirmed `seeking_fill` shift at T+15m and detaches its fill request.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        shift_id: Target `seeking_fill` shift UUID.
        curr_time: Current UTC timestamp at or after `shift.start_utc + 15m`.

    Returns:
        An `AutoVacateUnconfirmedNoShowResult`, or `None` if the rotation does not exist.
    """
    return await handle_auto_vacate_unconfirmed_noshow(
        rotation_id=rotation_id,
        server_id=server_id,
        shift_id=shift_id,
        curr_time=curr_time,
    )
