from collections.abc import Iterable

from sqlalchemy.exc import IntegrityError

from data import client
from data.common.clock import pin_clock
from data.common.errors import RoleOverlapError, is_check_violation, is_unique_violation
from data.common.types import UNSET, SnowflakeInput, UnsetType
from data.common.validators import normalize_optional_snowflake, normalize_snowflake
from data.config import executors
from data.config.cache import invalidate_server_config_cache
from data.config.constants import (
    SERVER_CONFIG_MAX_ADMIN_ROLES,
    SERVER_CONFIG_MAX_BLOCKED_ROLES,
    EmbedColor,
)
from data.config.models import ServerConfig
from data.config.validators import (
    ensure_disjoint_roles,
    ensure_distinct_fame_emojis,
    normalize_config_role_ids,
    normalize_optional_emoji,
    validate_embed_color,
)


async def handle_update_server_config(
    *,
    server_id: SnowflakeInput,
    embed_color: EmbedColor | str | UnsetType = UNSET,
    admin_role_ids: Iterable[SnowflakeInput] | UnsetType = UNSET,
    blocked_role_ids: Iterable[SnowflakeInput] | UnsetType = UNSET,
    party_divider_role_id: SnowflakeInput | UnsetType | None = UNSET,
    fame_emoji_id: str | UnsetType | None = UNSET,
    defame_emoji_id: str | UnsetType | None = UNSET,
) -> ServerConfig:
    """Validates config inputs, upserts server config and roles atomically, and invalidates cache."""
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")
    validated_color = UNSET if isinstance(embed_color, UnsetType) else validate_embed_color(embed_color)
    normalized_admin_roles = (
        UNSET
        if isinstance(admin_role_ids, UnsetType)
        else normalize_config_role_ids(
            admin_role_ids,
            max_roles=SERVER_CONFIG_MAX_ADMIN_ROLES,
            param_name="admin_role_ids",
        )
    )
    normalized_blocked_roles = (
        UNSET
        if isinstance(blocked_role_ids, UnsetType)
        else normalize_config_role_ids(
            blocked_role_ids,
            max_roles=SERVER_CONFIG_MAX_BLOCKED_ROLES,
            param_name="blocked_role_ids",
        )
    )
    if not isinstance(normalized_admin_roles, UnsetType) and not isinstance(normalized_blocked_roles, UnsetType):
        ensure_disjoint_roles(
            admin_role_ids=normalized_admin_roles,
            blocked_role_ids=normalized_blocked_roles,
        )

    normalized_divider = (
        UNSET
        if isinstance(party_divider_role_id, UnsetType)
        else normalize_optional_snowflake(party_divider_role_id, field_name="party_divider_role_id")
    )
    normalized_fame = (
        UNSET
        if isinstance(fame_emoji_id, UnsetType)
        else normalize_optional_emoji(fame_emoji_id, field_name="fame_emoji_id")
    )
    normalized_defame = (
        UNSET
        if isinstance(defame_emoji_id, UnsetType)
        else normalize_optional_emoji(defame_emoji_id, field_name="defame_emoji_id")
    )
    if not isinstance(normalized_fame, UnsetType) and not isinstance(normalized_defame, UnsetType):
        ensure_distinct_fame_emojis(fame_emoji_id=normalized_fame, defame_emoji_id=normalized_defame)

    sync_roles = not isinstance(normalized_admin_roles, UnsetType) or not isinstance(
        normalized_blocked_roles, UnsetType
    )

    with pin_clock():
        async with client.get_transaction() as session:
            try:
                saved = await executors.upsert_server_config_row(
                    session=session,
                    server_id=normalized_server_id,
                    embed_color=validated_color,
                    party_divider_role_id=normalized_divider,
                    fame_emoji_id=normalized_fame,
                    defame_emoji_id=normalized_defame,
                )
            except IntegrityError as err:
                if is_check_violation(exc=err, constraint_name="ck_server_configs_distinct_fame_emojis"):
                    raise ValueError("fame_emoji_id and defame_emoji_id must be different") from err
                raise

            if sync_roles:
                try:
                    await executors.sync_server_config_roles(
                        session=session,
                        server_id=normalized_server_id,
                        admin_role_ids=normalized_admin_roles,
                        blocked_role_ids=normalized_blocked_roles,
                    )
                except IntegrityError as err:
                    if is_unique_violation(exc=err, constraint_name="pk_server_config_roles"):
                        raise RoleOverlapError("admin_role_ids and blocked_role_ids cannot overlap") from err
                    raise
                reloaded = await executors.select_server_config(session=session, server_id=normalized_server_id)
                if reloaded is not None:
                    saved = reloaded

    invalidate_server_config_cache(server_id=normalized_server_id)
    return saved


async def handle_delete_server_config(*, server_id: SnowflakeInput) -> ServerConfig | None:
    """Validates `server_id`, deletes the server configuration, and invalidates cache."""
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")
    async with client.get_transaction() as session:
        deleted = await executors.delete_server_config_row(session=session, server_id=normalized_server_id)
    invalidate_server_config_cache(server_id=normalized_server_id)
    return deleted
