from collections.abc import Iterable
from datetime import datetime

from sqlalchemy.exc import IntegrityError, NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession

from data import client
from data.common.errors import RoleOverlapError, is_check_violation, is_commit_ambiguous_error, is_unique_violation
from data.common.retry import run_transaction
from data.common.types import UNSET, SnowflakeInput, UnsetType
from data.config import executors
from data.config.cache import (
    delete_cached_server_config,
    invalidate_server_config_cache,
    put_cached_server_config,
    server_config_lock,
)
from data.config.constants import EmbedColor
from data.config.models import ServerConfig
from data.config.validators import (
    DeleteServerConfigInput,
    UpdateServerConfigInput,
    ensure_disjoint_roles,
)


async def handle_update_server_config(
    *,
    server_id: SnowflakeInput,
    curr_time: datetime,
    embed_color: EmbedColor | str | UnsetType = UNSET,
    admin_role_ids: Iterable[SnowflakeInput] | UnsetType = UNSET,
    blocked_role_ids: Iterable[SnowflakeInput] | UnsetType = UNSET,
    party_divider_role_id: SnowflakeInput | UnsetType | None = UNSET,
    fame_emoji_id: SnowflakeInput | UnsetType | None = UNSET,
    defame_emoji_id: SnowflakeInput | UnsetType | None = UNSET,
) -> ServerConfig:
    """Validates config inputs, upserts server config and roles atomically, and invalidates cache."""
    params = UpdateServerConfigInput(
        server_id=server_id,
        curr_time=curr_time,
        embed_color=embed_color,
        admin_role_ids=admin_role_ids,
        blocked_role_ids=blocked_role_ids,
        party_divider_role_id=party_divider_role_id,
        fame_emoji_id=fame_emoji_id,
        defame_emoji_id=defame_emoji_id,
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

    async with server_config_lock(server_id=params.server_id):
        scope = client.get_client_cache_scope()
        try:
            saved = await run_transaction(_write, idempotent=True)
        except BaseException as err:
            # Clean rollbacks leave Postgres unchanged, so keep the cached config intact;
            # ambiguous commits and cancellations mark this server dirty for next-read reload.
            if not isinstance(err, Exception) or is_commit_ambiguous_error(exc=err):
                invalidate_server_config_cache(server_id=params.server_id, scope=scope)
            raise
        put_cached_server_config(config=saved, scope=scope)
        return saved


async def handle_delete_server_config(*, server_id: SnowflakeInput) -> ServerConfig | None:
    """Validates `server_id`, deletes the server configuration, and writes default config through to cache."""
    params = DeleteServerConfigInput(server_id=server_id)

    async def _write(session: AsyncSession) -> ServerConfig | None:
        return await executors.delete_server_config_row(session=session, server_id=params.server_id)

    async with server_config_lock(server_id=params.server_id):
        scope = client.get_client_cache_scope()
        try:
            deleted = await run_transaction(_write)
        except BaseException as err:
            if not isinstance(err, Exception) or is_commit_ambiguous_error(exc=err):
                invalidate_server_config_cache(server_id=params.server_id, scope=scope)
            raise
        delete_cached_server_config(server_id=params.server_id, scope=scope)
        return deleted
