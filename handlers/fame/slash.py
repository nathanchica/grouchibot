import logging
from typing import Any

import discord

from data.metrics.constants import MetricOutcome
from domain.errors import AdminPermissionError
from domain.fame.errors import FameError
from domain.fame.models import FameActionSpec
from domain.fame.rules import validate_fame_target
from handlers.common import (
    mark_command_error_outcome,
    set_command_metric_outcome,
    validate_interaction_guild,
)
from services.context import GuildContext
from services.fame.actions import adjust_user_fame, set_user_fame_as_admin
from services.fame.common import get_user_fame_summary, load_server_fame_board
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR
from utils.interactions import (
    ensure_interaction_deferred,
    get_interaction_deferred_mode,
    send_deferred_ephemeral_notice,
    send_ephemeral_followup_error,
)
from views.context import ViewContext
from views.fame.board_image import build_fame_board_payload
from views.fame.board_view import FameBoardView
from views.fame.formatting import (
    FAME_BOARD_PAGE_SIZE,
    build_fame_action_embed,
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
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        message = format_fame_error_message(error=err)
        is_done = getattr(interaction.response, "is_done", None)
        if callable(is_done) and is_done() is True:
            await send_deferred_ephemeral_notice(
                interaction=interaction,
                message=message,
                deferred_mode=get_interaction_deferred_mode(interaction=interaction),
            )
        else:
            await interaction.response.send_message(message, ephemeral=True)
        return False

    return True


async def handle_slash_adjust_fame(
    *,
    interaction: discord.Interaction,
    user: discord.Member,
    spec: FameActionSpec,
) -> None:
    """Handles standard single-target `/fame raise` and `/fame drop` adjustments."""
    if not await _validate_slash_target(interaction=interaction, user=user, allow_self=False, action=spec.action):
        return

    await ensure_interaction_deferred(interaction=interaction)
    ctx = GuildContext.from_interaction(interaction=interaction)
    try:
        await adjust_user_fame(
            ctx=ctx,
            actor=interaction.user,
            target=user,
            spec=spec,
        )
    except FameError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_ephemeral_followup_error(interaction=interaction, message=format_fame_error_message(error=err))
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception("Failed to %s fame for user %s", spec.action_past, user.id)
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
        return

    reply_text = format_fame_reply_message(
        actor_id=interaction.user.id,
        target_ids=[user.id],
        action_past=spec.action_past,
        emoji_display=None,
        join_count=0,
    )
    await interaction.followup.send(
        reply_text,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def handle_slash_set_fame(
    *,
    interaction: discord.Interaction,
    user: discord.Member,
    value: int,
) -> None:
    """Handles `/fame set` admin fame overwrite commands."""
    if not await _validate_slash_target(interaction=interaction, user=user, allow_self=True, action="set"):
        return

    await ensure_interaction_deferred(interaction=interaction)
    ctx = GuildContext.from_interaction(interaction=interaction)
    try:
        result = await set_user_fame_as_admin(
            ctx=ctx,
            actor=interaction.user,
            target=user,
            new_fame=value,
        )
    except AdminPermissionError:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_ephemeral_followup_error(interaction=interaction, message=ADMIN_PERMISSION_ERROR)
        return
    except FameError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_ephemeral_followup_error(interaction=interaction, message=format_fame_error_message(error=err))
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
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
    interaction: discord.Interaction,
    user: discord.Member | None = None,
) -> None:
    """Handles `/fame check` commands displaying a server member's fame level."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    await ensure_interaction_deferred(interaction=interaction)
    target = user or interaction.user
    ctx = GuildContext.from_interaction(interaction=interaction)
    try:
        summary = await get_user_fame_summary(
            ctx=ctx,
            user=target,
        )
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception("Failed to check fame for user %s in server %s", target.id, ctx.guild_id)
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
        return

    embed = build_fame_check_embed(
        target=target,
        total_fame=summary.total_fame,
        embed_color=summary.embed_color,
    )
    await interaction.followup.send(embed=embed)


async def handle_slash_fame_board(
    *,
    interaction: discord.Interaction,
) -> None:
    """Handles `/fame board` commands displaying the server's fame board and 7-day deltas."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    await ensure_interaction_deferred(interaction=interaction)
    ctx = GuildContext.from_interaction(interaction=interaction)
    try:
        loaded = await load_server_fame_board(
            ctx=ctx,
            page=0,
            page_size=FAME_BOARD_PAGE_SIZE,
        )
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception("Failed to load fame board in server %s", ctx.guild_id)
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
        return

    payload = await build_fame_board_payload(
        board_page=loaded.page,
        profiles=loaded.profiles,
        embed_color=loaded.embed_color,
        guild=ctx.guild,
    )
    send_kwargs: dict[str, Any] = {}
    if payload.embed is not None:
        send_kwargs["embed"] = payload.embed
    if payload.file is not None:
        send_kwargs["file"] = payload.file

    if loaded.page.total_pages <= 1:
        await interaction.followup.send(**send_kwargs)
        return

    view = FameBoardView(
        view_ctx=ViewContext.from_interaction(
            interaction=interaction,
            embed_color=loaded.embed_color,
        ),
        board_page=loaded.page,
        profiles=loaded.profiles,
    )
    try:
        view.message = await interaction.followup.send(**send_kwargs, view=view, wait=True)
    except Exception:
        view.stop()
        raise
