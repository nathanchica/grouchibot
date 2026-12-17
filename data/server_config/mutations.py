from collections.abc import Iterable
from datetime import datetime

from data.common.types import SnowflakeInput
from data.server_config.constants import EmbedColor
from data.server_config.models import ServerConfig
from data.server_config.mutation_handlers import handle_delete_server_config, handle_update_server_config
from utils.types import UNSET, UnsetType


async def update_server_config(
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
    """Creates or partially updates a server's configuration.

    Args:
        server_id: Server Discord snowflake ID.
        curr_time: Current UTC timestamp written to config `created_at`/`updated_at` fields.
        embed_color: Preset embed color or name to set, or `UNSET` to leave unchanged.
        admin_role_ids: Replacement admin role IDs (deduplicated, disjoint from blocked roles),
            or `UNSET` to leave unchanged.
        blocked_role_ids: Replacement blocked role IDs (deduplicated, disjoint from admin roles),
            or `UNSET` to leave unchanged.
        party_divider_role_id: Divider role ID for newly created party roles, `None` to clear,
            or `UNSET` to leave unchanged.
        fame_emoji_id: Custom emoji ID or Unicode emoji for fame reactions, `None` to clear,
            or `UNSET` to leave unchanged.
        defame_emoji_id: Custom emoji ID or Unicode emoji for defame reactions, `None` to clear,
            or `UNSET` to leave unchanged.

    Returns:
        The persisted `ServerConfig` with updated `roles`.
    """
    return await handle_update_server_config(
        server_id=server_id,
        curr_time=curr_time,
        embed_color=embed_color,
        admin_role_ids=admin_role_ids,
        blocked_role_ids=blocked_role_ids,
        party_divider_role_id=party_divider_role_id,
        fame_emoji_id=fame_emoji_id,
        defame_emoji_id=defame_emoji_id,
    )


async def delete_server_config(
    *,
    server_id: SnowflakeInput,
) -> ServerConfig | None:
    """Deletes a server's configuration record.

    Args:
        server_id: Server Discord snowflake ID.

    Returns:
        The deleted `ServerConfig` (with its loaded `roles`), or `None` if no config row existed.
    """
    return await handle_delete_server_config(server_id=server_id)
