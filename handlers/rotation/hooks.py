"""Discord member gateway handlers for rotation blocked-role updates and server departures."""

import asyncio
import logging

import discord
from discord.ext import commands

from data.rotation.cache import peek_cached_server_channel_bindings
from data.server_config.cache import get_cached_server_config, peek_cached_server_config
from handlers.rotation.common import is_positive_snowflake
from services.context import GuildContext
from services.rotation.hooks import reconcile_departed_guild_members
from services.rotation_hooks import notify_rotation_user_updated
from utils.user import is_bot_or_system_user

logger = logging.getLogger(__name__)


def _guild_may_have_rotations(*, server_id: int, running_only: bool) -> bool:
    """Returns True unless the warm channel-binding cache proves `server_id` has no target rotations."""
    cached_bindings = peek_cached_server_channel_bindings(server_id=server_id)
    if cached_bindings is None:
        return True
    if running_only:
        return any(binding.is_running_rotation for binding in cached_bindings.values())
    return any(binding.is_rotation for binding in cached_bindings.values())


async def _reconcile_member_departure(
    *,
    bot: commands.Bot,
    guild_id: object,
    guild: discord.Guild | None,
    user: object,
) -> None:
    """Removes a departed user from guild rotations while skipping non-rotation guilds in O(1) memory."""
    # Phase 1: Fast-exit for disabled DB mode, bots/system accounts, or invalid IDs.
    if getattr(bot, "connect_db", True) is False or is_bot_or_system_user(user):
        return

    user_id = getattr(user, "id", None)
    if not is_positive_snowflake(guild_id) or not is_positive_snowflake(user_id):
        return

    # Phase 2: Skip guilds whose warm channel-binding cache has zero rotations (stopped or running).
    if not _guild_may_have_rotations(server_id=guild_id, running_only=False):
        return

    # Phase 3: Remove the departed member from all guild rotations without disrupting gateway dispatch.
    resolved_guild = guild if guild is not None else bot.get_guild(guild_id)
    try:
        await reconcile_departed_guild_members(
            ctx=GuildContext(guild_id=guild_id, guild=resolved_guild, bot=bot),
            user_ids=(user_id,),
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception(
            "Failed to reconcile departed member %s in server %s",
            user_id,
            guild_id,
        )


async def handle_rotation_member_update(
    *,
    bot: commands.Bot,
    before: discord.Member,
    after: discord.Member,
) -> None:
    """Notifies the rotation worker in O(1) memory when a member's blocked roles change."""
    # Phase 1: Fast-exit for disabled DB mode, bots/system accounts, or non-role profile edits.
    if getattr(bot, "connect_db", True) is False or is_bot_or_system_user(after):
        return

    # Member.roles builds and sorts a new list on each access, so read each member's roles once.
    before_roles = before.roles
    after_roles = after.roles
    if before_roles == after_roles:
        return

    guild_id = getattr(getattr(after, "guild", None), "id", None)
    user_id = getattr(after, "id", None)
    if not is_positive_snowflake(guild_id) or not is_positive_snowflake(user_id):
        return

    # Phase 2: Skip guilds whose warm channel-binding cache has no running rotations.
    if not _guild_may_have_rotations(server_id=guild_id, running_only=True):
        return

    changed_role_ids = {role.id for role in before_roles} ^ {role.id for role in after_roles}
    if not changed_role_ids:
        return

    # Phase 3: Check blocked-role overlap from the warm config cache, falling back to DB only on cache miss.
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

    # Phase 4: Queue a server-scoped user reconciliation on the background worker.
    notify_rotation_user_updated(user_id=user_id, server_id=guild_id)


async def handle_rotation_member_remove(
    *,
    bot: commands.Bot,
    member: discord.Member,
) -> None:
    """Cleans up cached departed members from guild rotations with zero DB work for non-rotation guilds."""
    guild = getattr(member, "guild", None)
    guild_id = getattr(guild, "id", None)
    await _reconcile_member_departure(
        bot=bot,
        guild_id=guild_id,
        guild=guild,
        user=member,
    )


async def handle_rotation_raw_member_remove(
    *,
    bot: commands.Bot,
    payload: discord.RawMemberRemoveEvent,
) -> None:
    """Cleans up uncached departed members from guild rotations when on_member_remove does not fire."""
    await _reconcile_member_departure(
        bot=bot,
        guild_id=getattr(payload, "guild_id", None),
        guild=None,
        user=getattr(payload, "user", None),
    )
