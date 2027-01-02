import logging
from typing import Final

import discord
from discord import app_commands

from data.metrics.constants import MetricOutcome
from domain.timezone import MAX_TIMEZONE_AUTOCOMPLETE_RESULTS
from domain.user_settings.errors import UserSettingsError
from domain.user_settings.models import TimezoneClearImpact
from handlers.common import (
    mark_command_error_outcome,
    set_command_metric_outcome,
    validate_interaction_guild,
)
from services.common import get_embed_color
from services.context import GuildContext
from services.user_settings.actions import (
    clear_user_timezone,
    inspect_timezone_clear_impact,
    load_user_settings,
    search_timezone_candidates,
    set_user_timezone,
)
from services.user_settings.types import UpdateTimezoneResult
from utils.constants import GENERIC_ERROR
from utils.interactions import edit_ephemeral_deferred_error, edit_original_view, ensure_interaction_deferred
from views.context import ViewContext
from views.user_settings.clear_timezone_view import TimezoneClearConfirmView
from views.user_settings.formatting import (
    format_timezone_autocomplete_label,
    format_timezone_updated_message,
    format_user_settings_error_message,
)
from views.user_settings.settings_view import UserSettingsView

logger = logging.getLogger(__name__)

CLEAR_TIMEZONE_KEYWORD: Final[str] = "clear"
CLEAR_TIMEZONE_CHOICE_NAME: Final[str] = "Clear timezone (unset)"


async def handle_slash_settings_timezone_autocomplete(
    *,
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    """Returns up to 25 canonical IANA timezone autocomplete choices for the active guild."""
    try:
        ctx = GuildContext.from_interaction(interaction=interaction)
    except ValueError:
        return []

    try:
        candidates = search_timezone_candidates(query=current)
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.warning(
            "Failed to load timezone autocomplete candidates in server %s",
            ctx.guild_id,
            exc_info=True,
        )
        return []

    choices = [
        app_commands.Choice(
            name=format_timezone_autocomplete_label(info=info),
            value=info.iana,
        )
        for info in candidates
    ]
    normalized = current.strip().lower()
    if len(normalized) >= 2 and CLEAR_TIMEZONE_KEYWORD.startswith(normalized):
        choices = choices[: MAX_TIMEZONE_AUTOCOMPLETE_RESULTS - 1]
        choices.append(app_commands.Choice(name=CLEAR_TIMEZONE_CHOICE_NAME, value=CLEAR_TIMEZONE_KEYWORD))
    return choices


async def handle_slash_settings_view(*, interaction: discord.Interaction) -> None:
    """Sends an ephemeral read-only `UserSettingsView` displaying the caller's personal settings."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
    try:
        snapshot = await load_user_settings(user=interaction.user, use_cache=True)
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception(
            "Failed to load /settings view for user %s in server %s",
            interaction.user.id,
            ctx.guild_id,
        )
        await edit_ephemeral_deferred_error(interaction=interaction, message=GENERIC_ERROR)
        return

    view = UserSettingsView(
        snapshot=snapshot,
        embed_color=embed_color,
    )
    await edit_original_view(interaction=interaction, view=view)


async def handle_slash_settings_timezone(
    *,
    interaction: discord.Interaction,
    timezone: str,
) -> None:
    """Sets or clears the caller's personal timezone ephemerally."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
    confirm_impact: TimezoneClearImpact | None = None
    confirm_embed_color: int | None = None
    result: UpdateTimezoneResult | None = None
    try:
        if timezone.strip().lower() == CLEAR_TIMEZONE_KEYWORD:
            impact = await inspect_timezone_clear_impact(user=interaction.user)
            if impact.current_timezone is not None and impact.has_saved_availability:
                confirm_impact = impact
                confirm_embed_color = await get_embed_color(guild_id=ctx.guild_id)
            else:
                result = await clear_user_timezone(user=interaction.user, ctx=ctx)
        else:
            result = await set_user_timezone(
                user=interaction.user,
                raw_timezone=timezone,
                ctx=ctx,
            )
    except UserSettingsError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await edit_ephemeral_deferred_error(
            interaction=interaction,
            message=format_user_settings_error_message(error=err),
        )
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception(
            "Failed to update /settings timezone for user %s in server %s",
            interaction.user.id,
            ctx.guild_id,
        )
        await edit_ephemeral_deferred_error(interaction=interaction, message=GENERIC_ERROR)
        return

    if confirm_impact is not None and confirm_embed_color is not None:
        view = TimezoneClearConfirmView(
            view_ctx=ViewContext.from_interaction(interaction=interaction, embed_color=confirm_embed_color),
            impact=confirm_impact,
            is_ephemeral=True,
            interaction=interaction,
        )
        await edit_original_view(interaction=interaction, view=view)
        return

    assert result is not None
    await interaction.edit_original_response(
        content=format_timezone_updated_message(result=result),
        allowed_mentions=discord.AllowedMentions.none(),
    )
