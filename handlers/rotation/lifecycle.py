"""Slash command and channel-deletion handlers for rotation start/stop lifecycle."""

import logging

import discord
from discord.ext import commands

from data.rotation.cache import get_cached_channel_binding, lookup_cached_channel_binding
from handlers.rotation.common import (
    execute_bound_rotation_command,
    is_positive_snowflake,
    publish_public_rotation_view,
)
from services.context import GuildContext
from services.rotation.lifecycle import (
    auto_stop_unreachable_rotation,
    start_server_rotation,
    stop_server_rotation,
)
from views.rotation.lifecycle_views import build_rotation_started_view, build_rotation_stopped_view

logger = logging.getLogger(__name__)


async def handle_slash_rotation_start(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
) -> None:
    """Starts the bound channel's rotation and posts the public 24-hour schedule start card."""
    executed = await execute_bound_rotation_command(
        bot=bot,
        interaction=interaction,
        action="start",
        command_label="/rotation start",
        log=logger,
        default_ephemeral=False,
        operation=lambda ctx, rotation_ref: start_server_rotation(
            ctx=ctx,
            actor=interaction.user,
            rotation=rotation_ref,
        ),
    )
    if executed is None:
        return

    _ctx, outcome, embed_color, is_ephemeral = executed
    view, allowed_mentions = build_rotation_started_view(outcome=outcome, embed_color=embed_color)
    await publish_public_rotation_view(
        interaction=interaction,
        view=view,
        is_ephemeral=is_ephemeral,
        ephemeral_confirmation="Rotation started.",
        allowed_mentions=allowed_mentions,
        log=logger,
    )


async def handle_slash_rotation_stop(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
) -> None:
    """Stops the bound channel's running rotation and posts a non-pinging public confirmation card."""
    executed = await execute_bound_rotation_command(
        bot=bot,
        interaction=interaction,
        action="stop",
        command_label="/rotation stop",
        log=logger,
        default_ephemeral=False,
        operation=lambda ctx, rotation_ref: stop_server_rotation(
            ctx=ctx,
            actor=interaction.user,
            rotation=rotation_ref,
        ),
    )
    if executed is None:
        return

    _ctx, outcome, embed_color, is_ephemeral = executed
    view = build_rotation_stopped_view(outcome=outcome, embed_color=embed_color)
    await publish_public_rotation_view(
        interaction=interaction,
        view=view,
        is_ephemeral=is_ephemeral,
        ephemeral_confirmation="Rotation stopped.",
        log=logger,
    )


async def handle_rotation_channel_or_thread_deleted(
    *,
    bot: commands.Bot,
    guild_id: int | None,
    channel_id: int | None,
    reason: str,
) -> None:
    """Auto-stops a running rotation when its bound channel or thread is deleted, with zero DB work on misses."""
    if not is_positive_snowflake(guild_id) or not is_positive_snowflake(channel_id):
        return
    if getattr(bot, "connect_db", True) is False:
        return

    # Phase 1: Check the authoritative in-memory channel cache first to avoid DB reads on unrelated channels.
    found, binding = lookup_cached_channel_binding(server_id=guild_id, channel_id=channel_id)
    if not found:
        # Fall back to loading the server's channel bindings only when the cache is cold or dirty.
        try:
            binding = await get_cached_channel_binding(server_id=guild_id, channel_id=channel_id)
        except Exception:
            logger.exception(
                "Failed to check rotation binding for deleted channel %s in server %s",
                channel_id,
                guild_id,
            )
            return

    if binding is None or not binding.is_running_rotation:
        return

    # Phase 2: Stop the affected running rotation silently without disrupting Discord gateway event dispatch.
    try:
        ctx = GuildContext(guild_id=guild_id, guild=bot.get_guild(guild_id), bot=bot)
        await auto_stop_unreachable_rotation(
            ctx=ctx,
            rotation_id=binding.party_id,
            reason=reason,
        )
    except Exception:
        logger.exception(
            "Failed to auto-stop rotation %s after %s (server_id=%s, channel_id=%s)",
            binding.party_id,
            reason,
            guild_id,
            channel_id,
        )
