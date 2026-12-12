import logging

import discord

from data.metrics.constants import MetricOutcome
from handlers.common import (
    mark_command_error_outcome,
    set_command_metric_outcome,
    validate_interaction_guild,
)
from services.availability.actions import (
    clear_user_availability,
    load_availability_view,
    load_user_availability,
    parse_clear_scope,
    pause_user_availability,
    unpause_user_availability,
)
from services.availability.errors import AvailabilityError
from services.availability.types import AvailabilityClearScope
from services.common import get_embed_color
from services.context import GuildContext
from services.errors import AdminPermissionError
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR
from utils.interactions import (
    edit_ephemeral_deferred_error,
    edit_original_view,
    ensure_interaction_deferred,
    get_interaction_deferred_mode,
    send_deferred_ephemeral_notice,
    send_ephemeral_followup_error,
    send_ephemeral_notice,
    send_followup_view,
)
from views.availability.availability_view import AvailabilityView
from views.availability.clear_view import AvailabilityClearConfirmView
from views.availability.formatting import (
    format_availability_error_message,
    format_availability_not_set_message,
    format_availability_nothing_to_clear_message,
    format_availability_pause_result_message,
    format_availability_paused_message,
)
from views.availability.launcher_view import AvailabilityEditLauncherView
from views.availability.modals import AvailabilityModalKind
from views.common import ViewContext

logger = logging.getLogger(__name__)


async def _send_deferred_error(
    *,
    interaction: discord.Interaction,
    message: str,
    is_ephemeral: bool,
) -> None:
    if is_ephemeral:
        await edit_ephemeral_deferred_error(interaction=interaction, message=message)
    else:
        await send_ephemeral_followup_error(interaction=interaction, message=message)


async def handle_slash_availability_view(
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
    try:
        effective_view = await load_availability_view(
            target_user=target,
            viewer_user=interaction.user,
            force_utc=public,
            use_cache=True,
        )
        should_render_card = not effective_view.target_is_paused and (
            effective_view.target_has_availability or (is_self and is_ephemeral)
        )
        if should_render_card:
            embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except AvailabilityError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await _send_deferred_error(
            interaction=interaction,
            message=format_availability_error_message(error=err),
            is_ephemeral=is_ephemeral,
        )
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception(
            "Failed to load /availability view for target %s in server %s",
            target.id,
            ctx.guild_id,
        )
        await _send_deferred_error(
            interaction=interaction,
            message=GENERIC_ERROR,
            is_ephemeral=is_ephemeral,
        )
        return

    if not should_render_card:
        if effective_view.target_is_paused:
            message = format_availability_paused_message(
                target_user_id=effective_view.target_user_id,
                is_self=effective_view.is_self,
                is_ephemeral=is_ephemeral,
            )
        else:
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
        interaction=interaction if is_ephemeral else None,
    )
    if is_ephemeral:
        await edit_original_view(interaction=interaction, view=view)
        return

    view.message = await send_followup_view(interaction=interaction, view=view)


async def _handle_slash_availability_modal(
    *,
    interaction: discord.Interaction,
    kind: AvailabilityModalKind,
) -> None:
    if not await validate_interaction_guild(interaction=interaction):
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
    embed_color: int | None = None
    try:
        state = await load_user_availability(user=interaction.user, use_cache=True)
        if state.timezone_info is not None:
            embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except AvailabilityError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await edit_ephemeral_deferred_error(
            interaction=interaction,
            message=format_availability_error_message(error=err),
        )
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception(
            "Failed to open /availability %s modal for user %s in server %s",
            kind,
            interaction.user.id,
            ctx.guild_id,
        )
        await edit_ephemeral_deferred_error(interaction=interaction, message=GENERIC_ERROR)
        return

    if state.timezone_info is None:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await edit_ephemeral_deferred_error(
            interaction=interaction,
            message=format_availability_error_message(
                error=AvailabilityError.timezone_required(user_id=interaction.user.id),
            ),
        )
        return

    assert embed_color is not None
    view_ctx = ViewContext.from_interaction(interaction=interaction, embed_color=embed_color)
    view = AvailabilityEditLauncherView(
        view_ctx=view_ctx,
        kind=kind,
        state=state,
        is_ephemeral=True,
        interaction=interaction,
    )
    await edit_original_view(interaction=interaction, view=view)


async def handle_slash_availability_edit(*, interaction: discord.Interaction) -> None:
    """Opens a pre-filled recurring weekly availability modal via `/availability edit`."""
    await _handle_slash_availability_modal(interaction=interaction, kind="weekly")


async def handle_slash_availability_special(*, interaction: discord.Interaction) -> None:
    """Opens a pre-filled special-hours availability modal via `/availability special`."""
    await _handle_slash_availability_modal(interaction=interaction, kind="special")


async def handle_slash_availability_clear(
    *,
    interaction: discord.Interaction,
    scope: AvailabilityClearScope | str = AvailabilityClearScope.ALL,
) -> None:
    """Prompts ephemerally before clearing weekly, special, or all saved availability."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    try:
        resolved_scope = parse_clear_scope(raw_scope=scope)
    except AvailabilityError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        is_done = getattr(interaction.response, "is_done", None)
        message = format_availability_error_message(error=err)
        if callable(is_done) and is_done() is True:
            await send_deferred_ephemeral_notice(
                interaction=interaction,
                message=message,
                deferred_mode=get_interaction_deferred_mode(interaction=interaction),
            )
        else:
            await send_ephemeral_notice(interaction=interaction, message=message)
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
    has_active = False
    embed_color: int | None = None
    try:
        state = await load_user_availability(user=interaction.user, use_cache=True)
        has_active = state.has_active_for_scope(scope=resolved_scope)
        if not has_active:
            if state.has_persisted_for_scope(scope=resolved_scope):
                await clear_user_availability(
                    user=interaction.user,
                    scope=resolved_scope,
                    ctx=ctx,
                )
        else:
            embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except AvailabilityError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await edit_ephemeral_deferred_error(
            interaction=interaction,
            message=format_availability_error_message(error=err),
        )
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception(
            "Failed to prepare /availability clear (%s) for user %s in server %s",
            resolved_scope.value,
            interaction.user.id,
            ctx.guild_id,
        )
        await edit_ephemeral_deferred_error(interaction=interaction, message=GENERIC_ERROR)
        return

    if not has_active:
        await interaction.edit_original_response(
            content=format_availability_nothing_to_clear_message(scope=resolved_scope),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    assert embed_color is not None
    view_ctx = ViewContext.from_interaction(interaction=interaction, embed_color=embed_color)
    view = AvailabilityClearConfirmView(
        view_ctx=view_ctx,
        scope=resolved_scope,
        state=state,
        is_ephemeral=True,
        interaction=interaction,
    )
    await edit_original_view(interaction=interaction, view=view)


async def _handle_slash_availability_pause_toggle(
    *,
    interaction: discord.Interaction,
    user: discord.Member | None,
    is_paused: bool,
) -> None:
    if not await validate_interaction_guild(interaction=interaction):
        return

    target = user if user is not None and user.id != interaction.user.id else None
    target_user_id = target.id if target is not None else None
    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
    action_fn = pause_user_availability if is_paused else unpause_user_availability
    action_name = "pause" if is_paused else "unpause"
    try:
        result = await action_fn(
            user=target if target is not None else interaction.user,
            actor=interaction.user,
            ctx=ctx,
        )
    except AdminPermissionError:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await edit_ephemeral_deferred_error(interaction=interaction, message=ADMIN_PERMISSION_ERROR)
        return
    except AvailabilityError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await edit_ephemeral_deferred_error(
            interaction=interaction,
            message=format_availability_error_message(error=err),
        )
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception(
            "Failed to %s availability for user %s in server %s",
            action_name,
            target_user_id if target_user_id is not None else interaction.user.id,
            ctx.guild_id,
        )
        await edit_ephemeral_deferred_error(interaction=interaction, message=GENERIC_ERROR)
        return

    await interaction.edit_original_response(
        content=format_availability_pause_result_message(
            result=result,
            target_user_id=target_user_id,
        ),
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def handle_slash_availability_pause(
    *,
    interaction: discord.Interaction,
    user: discord.Member | None = None,
) -> None:
    """Pauses the caller's (or, for admins, a member's) availability schedule via `/availability pause`."""
    await _handle_slash_availability_pause_toggle(interaction=interaction, user=user, is_paused=True)


async def handle_slash_availability_unpause(
    *,
    interaction: discord.Interaction,
    user: discord.Member | None = None,
) -> None:
    """Resumes the caller's (or, for admins, a member's) paused availability via `/availability unpause`."""
    await _handle_slash_availability_pause_toggle(interaction=interaction, user=user, is_paused=False)
