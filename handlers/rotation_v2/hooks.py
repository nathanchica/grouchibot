"""O(1) Discord member and message gateway listeners for rotation v2."""

import asyncio
import logging

import discord
from discord.ext import commands

from data.rotation_v2.constants import RotationStatus
from data.rotation_v2.protocols import RotationChannelCacheProtocol
from data.server_config.cache import get_cached_server_config, peek_cached_server_config
from services.rotation_hooks import notify_rotation_user_updated
from utils.user import is_bot_or_system_user
from views.rotation_v2.common import extract_positive_snowflake

from .common import resolve_channel_cache
from .runtime import RotationV2Runtime, get_rotation_v2_runtime

logger = logging.getLogger(__name__)


def _guild_may_have_rotations(
    *,
    server_id: int,
    running_only: bool,
    channel_cache: RotationChannelCacheProtocol | None,
    runtime: RotationV2Runtime | None = None,
) -> bool:
    """Returns True unless the warm v2 channel cache proves `server_id` has no target rotations."""
    cache = resolve_channel_cache(channel_cache=channel_cache, runtime=runtime)
    cached_bindings = cache.peek_server_bindings(server_id=server_id)
    if cached_bindings is None:
        return True
    if running_only:
        return any(binding.status is RotationStatus.RUNNING for binding in cached_bindings.values())
    return bool(cached_bindings)


def _enqueue_member_departure(
    *,
    guild_id: int,
    user_id: int,
    runtime: RotationV2Runtime | None,
) -> None:
    resolved_runtime = runtime if runtime is not None else get_rotation_v2_runtime()
    if resolved_runtime is not None:
        resolved_runtime.hook_worker.enqueue_member_departure(server_id=guild_id, user_id=user_id)
        return
    notify_rotation_user_updated(user_id=user_id, server_id=guild_id)


async def handle_rotation_v2_member_update(
    *,
    bot: commands.Bot,
    before: discord.Member,
    after: discord.Member,
    runtime: RotationV2Runtime | None = None,
    channel_cache: RotationChannelCacheProtocol | None = None,
) -> None:
    """Enqueues a server-scoped user update in O(1) memory when a member's blocked roles change."""
    if getattr(bot, "connect_db", True) is False or is_bot_or_system_user(after):
        return

    # Member.roles allocates a sorted list per access, so read each snapshot once.
    before_roles = before.roles
    after_roles = after.roles
    if before_roles == after_roles:
        return

    guild_id = extract_positive_snowflake(value=getattr(getattr(after, "guild", None), "id", None))
    user_id = extract_positive_snowflake(value=getattr(after, "id", None))
    if guild_id is None or user_id is None:
        return

    # Blocked-role evictions also clear priority lists and pre-start seeds on stopped rotations.
    if not _guild_may_have_rotations(
        server_id=guild_id,
        running_only=False,
        channel_cache=channel_cache,
        runtime=runtime,
    ):
        return

    changed_role_ids = {role.id for role in before_roles} ^ {role.id for role in after_roles}
    if not changed_role_ids:
        return

    cached_config = peek_cached_server_config(server_id=guild_id)
    if cached_config is None:
        try:
            cached_config = await get_cached_server_config(server_id=guild_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Failed to load server config on member update for user %s in server %s",
                user_id,
                guild_id,
            )
            return

    if changed_role_ids.isdisjoint(cached_config.blocked_role_ids):
        return

    resolved_runtime = runtime if runtime is not None else get_rotation_v2_runtime()
    if resolved_runtime is not None:
        resolved_runtime.hook_worker.enqueue_user_update(user_id=user_id, server_id=guild_id)
        return
    notify_rotation_user_updated(user_id=user_id, server_id=guild_id)


async def handle_rotation_v2_member_remove(
    *,
    bot: commands.Bot,
    member: discord.Member,
    runtime: RotationV2Runtime | None = None,
    channel_cache: RotationChannelCacheProtocol | None = None,
) -> None:
    """Enqueues cleanup for cached departed members with zero DB work on non-rotation guilds."""
    if getattr(bot, "connect_db", True) is False or is_bot_or_system_user(member):
        return
    guild_id = extract_positive_snowflake(value=getattr(getattr(member, "guild", None), "id", None))
    user_id = extract_positive_snowflake(value=getattr(member, "id", None))
    if guild_id is None or user_id is None:
        return
    if not _guild_may_have_rotations(
        server_id=guild_id,
        running_only=False,
        channel_cache=channel_cache,
        runtime=runtime,
    ):
        return
    _enqueue_member_departure(guild_id=guild_id, user_id=user_id, runtime=runtime)


async def handle_rotation_v2_raw_member_remove(
    *,
    bot: commands.Bot,
    payload: discord.RawMemberRemoveEvent,
    runtime: RotationV2Runtime | None = None,
    channel_cache: RotationChannelCacheProtocol | None = None,
) -> None:
    """Enqueues cleanup for uncached departed members when `on_member_remove` does not fire."""
    if getattr(bot, "connect_db", True) is False:
        return
    user = getattr(payload, "user", None)
    if isinstance(user, discord.Member) or is_bot_or_system_user(user):
        return
    guild_id = extract_positive_snowflake(value=getattr(payload, "guild_id", None))
    user_id = extract_positive_snowflake(value=getattr(user, "id", None))
    if guild_id is None or user_id is None:
        return
    if not _guild_may_have_rotations(
        server_id=guild_id,
        running_only=False,
        channel_cache=channel_cache,
        runtime=runtime,
    ):
        return
    _enqueue_member_departure(guild_id=guild_id, user_id=user_id, runtime=runtime)


def handle_rotation_v2_message(
    *,
    bot: commands.Bot,
    message: discord.Message,
    runtime: RotationV2Runtime | None = None,
) -> None:
    """Tracks chat messages on sticky board channels in O(1) memory without DB queries."""
    if getattr(bot, "connect_db", True) is False:
        return
    channel_id = extract_positive_snowflake(value=getattr(getattr(message, "channel", None), "id", None))
    if channel_id is None:
        channel_id = extract_positive_snowflake(value=getattr(message, "channel_id", None))
    message_id = extract_positive_snowflake(value=getattr(message, "id", None))
    if channel_id is None or message_id is None:
        return
    resolved_runtime = runtime if runtime is not None else get_rotation_v2_runtime()
    if resolved_runtime is None:
        return
    resolved_runtime.sticky_publisher.handle_channel_message(
        channel_id=channel_id,
        message_id=message_id,
    )
