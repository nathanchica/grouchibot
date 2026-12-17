from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from data.availability import executors as availability_executors
from data.availability.cache import invalidate_user_availability_cache
from data.common.retry import run_transaction
from data.common.types import SnowflakeInput
from data.user_settings import executors
from data.user_settings.cache import invalidate_user_settings_cache
from data.user_settings.models import UserSettings
from data.user_settings.validators import DeleteUserSettingsInput, UpdateUserSettingsInput
from utils.types import UNSET, UnsetType


async def handle_update_user_settings(
    *,
    user_id: SnowflakeInput,
    curr_time: datetime,
    timezone: str | UnsetType | None = UNSET,
) -> UserSettings:
    """Validates settings inputs, upserts user settings atomically, and invalidates cache."""
    params = UpdateUserSettingsInput(
        user_id=user_id,
        curr_time=curr_time,
        timezone=timezone,
    )

    async def _write(session: AsyncSession) -> UserSettings:
        saved = await executors.upsert_user_settings_row(
            session=session,
            user_id=params.user_id,
            curr_time=params.curr_time,
            timezone=params.timezone,
        )
        if params.timezone is None:
            await availability_executors.delete_user_availability_profile_row(
                session=session,
                user_id=params.user_id,
            )
        return saved

    try:
        return await run_transaction(_write, idempotent=True)
    finally:
        invalidate_user_settings_cache(user_id=params.user_id)
        if params.timezone is None:
            invalidate_user_availability_cache(user_id=params.user_id)


async def handle_delete_user_settings(*, user_id: SnowflakeInput) -> UserSettings | None:
    """Validates `user_id`, deletes the user settings record, and invalidates cache."""
    params = DeleteUserSettingsInput(user_id=user_id)

    async def _write(session: AsyncSession) -> UserSettings | None:
        return await executors.delete_user_settings_row(session=session, user_id=params.user_id)

    try:
        return await run_transaction(_write)
    finally:
        invalidate_user_settings_cache(user_id=params.user_id)
        invalidate_user_availability_cache(user_id=params.user_id)
