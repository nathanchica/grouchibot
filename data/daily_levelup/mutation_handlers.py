from collections.abc import Iterable
from datetime import datetime

from sqlalchemy.exc import NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.retry import run_transaction
from data.daily_levelup import executors
from data.daily_levelup.models import ServerDailyLevelupConfig
from data.daily_levelup.validators import (
    DeleteDailyLevelupConfigInput,
    UpdateDailyLevelupConfigInput,
)
from utils.types import UNSET, UnsetType


async def handle_update_daily_levelup_config(
    *,
    server_id: int,
    curr_time: datetime,
    channel_id: int | UnsetType | None = UNSET,
    message: str | UnsetType | None = UNSET,
    allowed_role_ids: Iterable[int] | UnsetType = UNSET,
    show_streaks: bool | UnsetType = UNSET,
) -> ServerDailyLevelupConfig:
    """Validates daily level-up config inputs and atomically upserts config and allowed roles."""
    # Validate through model_validate so BeforeValidators reject strings for allowed_role_ids cleanly.
    params = UpdateDailyLevelupConfigInput.model_validate(
        {
            "server_id": server_id,
            "curr_time": curr_time,
            "channel_id": channel_id,
            "message": message,
            "allowed_role_ids": allowed_role_ids,
            "show_streaks": show_streaks,
        }
    )
    sync_roles = not isinstance(params.allowed_role_ids, UnsetType)

    async def _write(session: AsyncSession) -> ServerDailyLevelupConfig:
        # Step 1: Upsert the parent config row first so foreign keys on role rows are always satisfied.
        saved = await executors.upsert_daily_levelup_config_row(
            session=session,
            server_id=params.server_id,
            curr_time=params.curr_time,
            channel_id=params.channel_id,
            message=params.message,
            show_streaks=params.show_streaks,
        )

        # Step 2: Replace allowlisted roles if provided, then expire and reload so `saved.roles` is fresh.
        if sync_roles:
            await executors.sync_daily_levelup_roles(
                session=session,
                server_id=params.server_id,
                curr_time=params.curr_time,
                allowed_role_ids=params.allowed_role_ids,
            )
            session.expire_all()
            reloaded = await executors.select_daily_levelup_config(session=session, server_id=params.server_id)
            if reloaded is None:
                raise NoResultFound(f"ServerDailyLevelupConfig missing after upsert for server_id={params.server_id}")
            saved = reloaded

        return saved

    return await run_transaction(_write, idempotent=True)


async def handle_delete_daily_levelup_config(
    *,
    server_id: int,
) -> ServerDailyLevelupConfig | None:
    """Validates `server_id` and deletes the server's daily level-up configuration."""
    params = DeleteDailyLevelupConfigInput(server_id=server_id)

    async def _write(session: AsyncSession) -> ServerDailyLevelupConfig | None:
        return await executors.delete_daily_levelup_config_row(session=session, server_id=params.server_id)

    return await run_transaction(_write)
