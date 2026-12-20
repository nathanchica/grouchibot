from collections.abc import Iterable
from datetime import datetime

from sqlalchemy.exc import IntegrityError, NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.errors import RoleOverlapError, is_check_violation, is_unique_violation
from data.server_config import executors
from data.server_config.cache import (
    delete_cached_server_config,
    put_cached_server_config,
    run_server_config_mutation,
)
from data.server_config.constants import EmbedColor
from data.server_config.models import ServerConfig
from data.server_config.validators import (
    DeleteServerConfigInput,
    UpdateServerConfigInput,
    ensure_disjoint_roles,
)
from utils.types import UNSET, UnsetType


async def handle_update_server_config(
    *,
    server_id: int,
    curr_time: datetime,
    embed_color: EmbedColor | str | UnsetType = UNSET,
    admin_role_ids: Iterable[int] | UnsetType = UNSET,
    blocked_role_ids: Iterable[int] | UnsetType = UNSET,
    party_divider_role_id: int | UnsetType | None = UNSET,
    fame_emoji_id: str | int | UnsetType | None = UNSET,
    defame_emoji_id: str | int | UnsetType | None = UNSET,
) -> ServerConfig:
    """Validates config inputs, upserts server config and roles atomically, and writes through to cache."""
    # Validate through model_validate so BeforeValidators normalize iterables, strings, and emoji IDs cleanly.
    params = UpdateServerConfigInput.model_validate(
        {
            "server_id": server_id,
            "curr_time": curr_time,
            "embed_color": embed_color,
            "admin_role_ids": admin_role_ids,
            "blocked_role_ids": blocked_role_ids,
            "party_divider_role_id": party_divider_role_id,
            "fame_emoji_id": fame_emoji_id,
            "defame_emoji_id": defame_emoji_id,
        }
    )
    if not isinstance(params.admin_role_ids, UnsetType) and not isinstance(params.blocked_role_ids, UnsetType):
        ensure_disjoint_roles(
            admin_role_ids=params.admin_role_ids,
            blocked_role_ids=params.blocked_role_ids,
        )

    sync_roles = not isinstance(params.admin_role_ids, UnsetType) or not isinstance(params.blocked_role_ids, UnsetType)

    async def _write(session: AsyncSession) -> ServerConfig:
        try:
            saved = await executors.upsert_server_config_row(
                session=session,
                server_id=params.server_id,
                curr_time=params.curr_time,
                embed_color=params.embed_color,
                party_divider_role_id=params.party_divider_role_id,
                fame_emoji_id=params.fame_emoji_id,
                defame_emoji_id=params.defame_emoji_id,
            )
        except IntegrityError as err:
            if is_check_violation(exc=err, constraint_name="ck_server_configs_distinct_fame_emojis"):
                raise ValueError("fame_emoji_id and defame_emoji_id must be different") from err
            raise

        if sync_roles:
            try:
                await executors.sync_server_config_roles(
                    session=session,
                    server_id=params.server_id,
                    curr_time=params.curr_time,
                    admin_role_ids=params.admin_role_ids,
                    blocked_role_ids=params.blocked_role_ids,
                )
            except IntegrityError as err:
                if is_unique_violation(exc=err, constraint_name="pk_server_config_roles"):
                    raise RoleOverlapError("admin_role_ids and blocked_role_ids cannot overlap") from err
                raise
            session.expire_all()
            reloaded = await executors.select_server_config(session=session, server_id=params.server_id)
            if reloaded is None:
                raise NoResultFound(f"ServerConfig missing after upsert for server_id={params.server_id}")
            saved = reloaded

        return saved

    return await run_server_config_mutation(
        server_id=params.server_id,
        operation=_write,
        on_commit=lambda saved, scope: put_cached_server_config(config=saved, scope=scope),
        idempotent=True,
    )


async def handle_delete_server_config(*, server_id: int) -> ServerConfig | None:
    """Validates `server_id`, deletes the server configuration, and writes default config through to cache."""
    params = DeleteServerConfigInput(server_id=server_id)

    async def _write(session: AsyncSession) -> ServerConfig | None:
        return await executors.delete_server_config_row(session=session, server_id=params.server_id)

    return await run_server_config_mutation(
        server_id=params.server_id,
        operation=_write,
        on_commit=lambda _deleted, scope: delete_cached_server_config(server_id=params.server_id, scope=scope),
    )
