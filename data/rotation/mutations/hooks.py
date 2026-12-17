from collections.abc import Iterable
from datetime import datetime

from data.common.types import SnowflakeInput, UUIDInput
from data.rotation.mutation_handlers.hooks import handle_vacate_rotation_shifts_for_users
from data.rotation.types import VacateRotationShiftsForUsersResult


async def vacate_rotation_shifts_for_users(
    *,
    rotation_id: UUIDInput,
    server_id: SnowflakeInput,
    user_ids: Iterable[SnowflakeInput],
    curr_time: datetime,
) -> VacateRotationShiftsForUsersResult | None:
    """Atomically truncates active shifts and deletes upcoming shifts for one or more users.

    Args:
        rotation_id: Rotation UUID primary key.
        server_id: Server Discord snowflake ID.
        user_ids: Non-empty iterable of target user Discord snowflake IDs (deduplicated).
        curr_time: Current UTC cutoff timestamp for truncating active shifts and deleting future ones.

    Returns:
        A `VacateRotationShiftsForUsersResult` summarizing vacated shifts, or `None` if the rotation
        does not exist in `server_id`.
    """
    return await handle_vacate_rotation_shifts_for_users(
        rotation_id=rotation_id,
        server_id=server_id,
        user_ids=user_ids,
        curr_time=curr_time,
    )
