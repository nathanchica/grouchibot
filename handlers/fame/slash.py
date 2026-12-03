import logging

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.constants import FameSource
from handlers.common import validate_interaction_guild
from services.common import get_embed_color
from services.errors import AdminPermissionError
from services.fame.actions import adjust_user_fame, set_user_fame_as_admin
from services.fame.common import get_user_fame_summary, validate_fame_message, validate_fame_target
from services.fame.errors import FameError
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR, MAX_FAME_MESSAGE_LENGTH
from utils.interactions import send_ephemeral_followup_error
from views.fame.card import FameActionView
from views.fame.formatting import (
    build_fame_action_embed,
    build_fame_board_embed,
    build_fame_check_embed,
    format_fame_error_message,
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
    db: AsyncIOMotorDatabase,
    interaction: discord.Interaction,
    user: discord.Member,
    delta: int,
    action: str,
    action_past: str,
    source: FameSource,
    message: str | None = None,
) -> None:
    """Handles standard single-target `/fame raise` and `/fame drop` adjustments."""
    if not await _validate_slash_target(interaction=interaction, user=user, allow_self=False, action=action):
        return

    try:
        normalized_message = validate_fame_message(
            message=message,
            max_length=MAX_FAME_MESSAGE_LENGTH,
        )
    except FameError as err:
        await interaction.response.send_message(
            format_fame_error_message(error=err),
            ephemeral=True,
        )
        return

    await interaction.response.defer()
    try:
        result = await adjust_user_fame(
            db=db,
            guild_id=interaction.guild.id,
            actor_id=interaction.user.id,
            target_id=user.id,
            delta=delta,
            action=action,
            source=source,
        )
    except FameError as err:
        await send_ephemeral_followup_error(interaction=interaction, message=format_fame_error_message(error=err))
        return
    except Exception:
        logger.exception("Failed to %s fame for user %s", action_past, user.id)
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
        return

    view = FameActionView(
        db=db,
        actor=interaction.user,
        targets=[user],
        action=action,
        action_past=action_past,
        delta=delta,
        card_id=result.card_id,
        message=normalized_message,
        embed_color=result.embed_color,
    )
    allowed_mentions = discord.AllowedMentions(
        everyone=False,
        roles=False,
        users=[interaction.user, user],
    )
    view.message = await interaction.followup.send(view=view, allowed_mentions=allowed_mentions)


async def handle_slash_set_fame(
    *,
    db: AsyncIOMotorDatabase,
    interaction: discord.Interaction,
    user: discord.Member,
    value: int,
) -> None:
    """Handles `/fame set` admin fame overwrite commands."""
    if not await _validate_slash_target(interaction=interaction, user=user, allow_self=True, action="set"):
        return

    await interaction.response.defer()
    try:
        result = await set_user_fame_as_admin(
            db=db,
            guild_id=interaction.guild.id,
            actor=interaction.user,
            target_id=user.id,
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
    db: AsyncIOMotorDatabase,
    interaction: discord.Interaction,
    user: discord.Member | None = None,
) -> None:
    """Handles `/fame check` commands displaying a server member's fame level."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    target = user or interaction.user
    summary = await get_user_fame_summary(
        db=db,
        guild_id=interaction.guild.id,
        user_id=target.id,
    )
    embed = build_fame_check_embed(
        target=target,
        total_fame=summary.total_fame,
        embed_color=summary.embed_color,
    )
    await interaction.response.send_message(embed=embed)


async def handle_slash_fame_board(
    *,
    db: AsyncIOMotorDatabase,
    interaction: discord.Interaction,
) -> None:
    """Handles the `/fame board` placeholder command."""
    guild_id = interaction.guild.id if interaction.guild is not None else None
    embed_color = await get_embed_color(db=db, guild_id=guild_id)
    embed = build_fame_board_embed(embed_color=embed_color)
    await interaction.response.send_message(embed=embed)
