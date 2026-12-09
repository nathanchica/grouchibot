import logging

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from handlers.common import validate_interaction_guild
from handlers.fame.common import send_fame_reply_message
from services.common import get_embed_color
from services.context import GuildContext
from services.errors import AdminPermissionError
from services.fame.actions import adjust_user_fame, set_user_fame_as_admin
from services.fame.common import (
    FameActionSpec,
    get_user_fame_summary,
    validate_fame_target,
)
from services.fame.errors import FameError
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR
from utils.interactions import send_ephemeral_followup_error
from views.fame.formatting import (
    build_fame_action_embed,
    build_fame_board_embed,
    build_fame_check_embed,
    format_fame_error_message,
    format_fame_reply_message,
)

logger = logging.getLogger(__name__)


async def _validate_slash_target(
    *,
    interaction: discord.Interaction,
    user: discord.Member,
    allow_self: bool = False,
    action: str = "raise",
) -> bool:
    """Validates slash guild context, target member, and self-action permissions before deferring."""
    if not await validate_interaction_guild(interaction=interaction):
        return False

    try:
        validate_fame_target(
            actor_id=interaction.user.id,
            target_id=user.id,
            target_is_bot=user.bot,
            allow_self=allow_self,
            action=action,
            target_is_system=getattr(user, "system", False) is True,
        )
    except FameError as err:
        await interaction.response.send_message(
            format_fame_error_message(error=err),
            ephemeral=True,
        )
        return False

    return True


async def handle_slash_adjust_fame(
    *,
    db: AsyncIOMotorDatabase | None,
    interaction: discord.Interaction,
    user: discord.Member,
    spec: FameActionSpec,
) -> None:
    """Handles standard single-target `/fame raise` and `/fame drop` adjustments."""
    if not await _validate_slash_target(interaction=interaction, user=user, allow_self=False, action=spec.action):
        return

    await interaction.response.defer()
    ctx = GuildContext.from_interaction(db=db, interaction=interaction)
    try:
        result = await adjust_user_fame(
            ctx=ctx,
            actor=interaction.user,
            target=user,
            spec=spec,
        )
    except FameError as err:
        await send_ephemeral_followup_error(interaction=interaction, message=format_fame_error_message(error=err))
        return
    except Exception:
        logger.exception("Failed to %s fame for user %s", spec.action_past, user.id)
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
        return

    reply_text = format_fame_reply_message(
        actor_id=interaction.user.id,
        target_ids=[user.id],
        action_past=spec.action_past,
        emoji_display=result.join_emoji.emoji_display if result.join_emoji is not None else None,
        join_count=0,
    )
    channel_id = (
        interaction.channel_id
        if interaction.channel_id is not None
        else getattr(getattr(interaction, "channel", None), "id", None)
    )
    await send_fame_reply_message(
        ctx=ctx,
        channel_id=channel_id,
        actor_id=interaction.user.id,
        target_ids=[user.id],
        join_emoji=result.join_emoji,
        send_reply=lambda: interaction.followup.send(
            reply_text,
            allowed_mentions=discord.AllowedMentions.none(),
            wait=True,
        ),
    )


async def handle_slash_set_fame(
    *,
    db: AsyncIOMotorDatabase | None,
    interaction: discord.Interaction,
    user: discord.Member,
    value: int,
) -> None:
    """Handles `/fame set` admin fame overwrite commands."""
    if not await _validate_slash_target(interaction=interaction, user=user, allow_self=True, action="set"):
        return

    await interaction.response.defer()
    ctx = GuildContext.from_interaction(db=db, interaction=interaction)
    try:
        result = await set_user_fame_as_admin(
            ctx=ctx,
            actor=interaction.user,
            target=user,
            new_fame=value,
        )
    except AdminPermissionError:
        await send_ephemeral_followup_error(interaction=interaction, message=ADMIN_PERMISSION_ERROR)
        return
    except FameError as err:
        await send_ephemeral_followup_error(interaction=interaction, message=format_fame_error_message(error=err))
        return
    except Exception:
        logger.exception("Failed to set fame for user %s", user.id)
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
        return

    embed = build_fame_action_embed(
        actor=interaction.user,
        target=user,
        action_past="set",
        new_total=result.new_total,
        embed_color=result.embed_color,
    )
    await interaction.followup.send(embed=embed)


async def handle_slash_check_fame(
    *,
    db: AsyncIOMotorDatabase | None,
    interaction: discord.Interaction,
    user: discord.Member | None = None,
) -> None:
    """Handles `/fame check` commands displaying a server member's fame level."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    target = user or interaction.user
    ctx = GuildContext.from_interaction(db=db, interaction=interaction)
    summary = await get_user_fame_summary(
        ctx=ctx,
        user=target,
    )
    embed = build_fame_check_embed(
        target=target,
        total_fame=summary.total_fame,
        embed_color=summary.embed_color,
    )
    await interaction.response.send_message(embed=embed)


async def handle_slash_fame_board(
    *,
    db: AsyncIOMotorDatabase | None,
    interaction: discord.Interaction,
) -> None:
    """Handles the `/fame board` placeholder command."""
    guild_id = interaction.guild.id if interaction.guild is not None else None
    embed_color = await get_embed_color(db=db, guild_id=guild_id, use_postgres=True)
    embed = build_fame_board_embed(embed_color=embed_color)
    await interaction.response.send_message(embed=embed)
