from collections.abc import Sequence
from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from data.availability import executors
from data.availability.cache import get_cached_user_availability
from data.availability.types import UserAvailabilityBatchEntry, UserAvailabilitySnapshot
from data.availability.validators import (
    GetAllUsersAvailabilityInput,
    GetUserAvailabilityInput,
    GetUsersAvailabilityInput,
)
from data.common.retry import run_read
from data.common.types import SnowflakeInput


async def handle_get_user_availability(
    *,
    user_id: SnowflakeInput,
    use_cache: bool = True,
) -> UserAvailabilitySnapshot:
    """Validates inputs and returns the user's availability snapshot from cache or PostgreSQL."""
    params = GetUserAvailabilityInput(user_id=user_id, use_cache=use_cache)

    if params.use_cache:
        return await get_cached_user_availability(user_id=params.user_id)

    async def _read(session: AsyncSession) -> UserAvailabilitySnapshot:
        profile = await executors.select_user_availability_profile(session=session, user_id=params.user_id)
        return profile.to_snapshot() if profile is not None else UserAvailabilitySnapshot(user_id=params.user_id)

    return await run_read(_read)


async def handle_get_users_availability(
    *,
    user_ids: Sequence[SnowflakeInput],
    override_start_date: date | None = None,
    override_end_date: date | None = None,
) -> list[UserAvailabilityBatchEntry]:
    """Validates inputs and batch-loads availability snapshots and timezones for `user_ids`."""
    params = GetUsersAvailabilityInput(
        user_ids=user_ids,  # type: ignore[arg-type]
        override_start_date=override_start_date,
        override_end_date=override_end_date,
    )
    if not params.user_ids:
        return []

    async def _read(session: AsyncSession) -> list[UserAvailabilityBatchEntry]:
        return await executors.select_users_availability(
            session=session,
            user_ids=params.user_ids,
            override_start_date=params.override_start_date,
            override_end_date=params.override_end_date,
        )

    return await run_read(_read)


async def handle_get_all_users_availability(
    *,
    override_start_date: date | None = None,
    override_end_date: date | None = None,
) -> list[UserAvailabilityBatchEntry]:
    """Validates inputs and batch-loads availability snapshots and timezones for all users."""
    params = GetAllUsersAvailabilityInput(
        override_start_date=override_start_date,
        override_end_date=override_end_date,
    )

    async def _read(session: AsyncSession) -> list[UserAvailabilityBatchEntry]:
        return await executors.select_all_users_availability(
            session=session,
            override_start_date=params.override_start_date,
            override_end_date=params.override_end_date,
        )

    return await run_read(_read)
