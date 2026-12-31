import logging

import discord

from data.metrics.constants import MetricOutcome
from handlers.common import (
    mark_command_error_outcome,
    set_command_metric_outcome,
    validate_interaction_guild,
)
from services.availability.actions import load_availability_view
from services.availability.errors import AvailabilityError
from services.common import authorize_server_admin, get_embed_color
from services.context import GuildContext
from services.errors import AdminPermissionError
from utils.constants import GENERIC_ERROR
from utils.interactions import (
    edit_original_view,
    ensure_interaction_deferred,
    send_deferred_error,
    send_followup_view,
)
from views.availability.availability_view import AvailabilityView
from views.availability.formatting import (
    format_availability_error_message,
    format_availability_not_set_message,
)
from views.context import ViewContext

logger = logging.getLogger(__name__)


async def handle_slash_availability(
    *,
    interaction: discord.Interaction,
    user: discord.Member | None = None,
    public: bool = False,
) -> None:
    """Displays personal or member availability ephemerally (viewer TZ) or publicly (UTC)."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    target = user if user is not None else interaction.user
    is_self = target.id == interaction.user.id
    is_ephemeral = not public
    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=is_ephemeral)

    should_render_card = False
    embed_color: int | None = None
    can_admin_pause = False
    try:
        effective_view = await load_availability_view(
            target_user=target,
            viewer_user=interaction.user,
            force_utc=public,
            use_cache=True,
        )
        # Render paused schedules as full cards; only non-self or public empty schedules stay plain text.
        should_render_card = effective_view.target_has_availability or (is_self and is_ephemeral)
        if should_render_card:
            embed_color = await get_embed_color(guild_id=ctx.guild_id)
            if is_ephemeral and not is_self and effective_view.target_has_availability:
                try:
                    await authorize_server_admin(guild_id=ctx.guild_id, user=interaction.user)
                    can_admin_pause = True
                except AdminPermissionError:
                    can_admin_pause = False
                except Exception:
                    # Fall back to read-only rendering if the admin role check cannot be completed.
                    logger.warning(
                        "Failed to verify admin status for /availability pause control in server %s",
                        ctx.guild_id,
                        exc_info=True,
                    )
                    can_admin_pause = False
    except AvailabilityError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_deferred_error(
            interaction=interaction,
            message=format_availability_error_message(error=err),
            is_ephemeral=is_ephemeral,
        )
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception(
            "Failed to load /availability for target %s in server %s",
            target.id,
            ctx.guild_id,
        )
        await send_deferred_error(
            interaction=interaction,
            message=GENERIC_ERROR,
            is_ephemeral=is_ephemeral,
        )
        return

    if not should_render_card:
        message = format_availability_not_set_message(target_user_id=effective_view.target_user_id)
        if is_ephemeral:
            await interaction.edit_original_response(
                content=message,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await interaction.followup.send(
                message,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        return

    assert embed_color is not None
    view_ctx = ViewContext.from_interaction(interaction=interaction, embed_color=embed_color)
    view = AvailabilityView(
        view_ctx=view_ctx,
        effective_view=effective_view,
        target_user=target,
        is_ephemeral=is_ephemeral,
        show_edit_controls=(is_self and is_ephemeral),
        show_admin_pause_control=can_admin_pause,
        interaction=interaction if is_ephemeral else None,
    )
    if is_ephemeral:
        await edit_original_view(interaction=interaction, view=view)
        return

    view.message = await send_followup_view(interaction=interaction, view=view)
