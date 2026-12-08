from collections.abc import Iterable

from sqlalchemy.exc import IntegrityError

from data import client
from data.common.clock import pin_clock
from data.common.errors import RoleOverlapError, is_check_violation, is_unique_violation
from data.common.types import UNSET, SnowflakeInput, UnsetType
from data.config import executors
from data.config.cache import invalidate_server_config_cache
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

    with pin_clock():
        async with client.get_transaction() as session:
            try:
                saved = await executors.upsert_server_config_row(
                    session=session,
                    server_id=params.server_id,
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
                        admin_role_ids=params.admin_role_ids,
                        blocked_role_ids=params.blocked_role_ids,
                    )
                except IntegrityError as err:
                    if is_unique_violation(exc=err, constraint_name="pk_server_config_roles"):
                        raise RoleOverlapError("admin_role_ids and blocked_role_ids cannot overlap") from err
                    raise
                session.expire_all()
                reloaded = await executors.select_server_config(session=session, server_id=params.server_id)
                if reloaded is not None:
                    saved = reloaded

    invalidate_server_config_cache(server_id=params.server_id)
    return saved


async def handle_delete_server_config(*, server_id: SnowflakeInput) -> ServerConfig | None:
    """Validates `server_id`, deletes the server configuration, and invalidates cache."""
    params = DeleteServerConfigInput(server_id=server_id)
    async with client.get_transaction() as session:
        deleted = await executors.delete_server_config_row(session=session, server_id=params.server_id)
    invalidate_server_config_cache(server_id=params.server_id)
    return deleted
