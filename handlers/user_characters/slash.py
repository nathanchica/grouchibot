import asyncio
import logging

import discord
from discord import app_commands

from data.metrics.constants import MetricOutcome
from handlers.common import (
    AUTOCOMPLETE_LOOKUP_TIMEOUT_SECONDS,
    extract_namespace_user_id,
    mark_command_error_outcome,
    set_command_metric_outcome,
    validate_interaction_guild,
)
from handlers.user_characters.common import record_classicrank_error_outcome
from services.classicrank.actions import lookup_classicrank_character
from services.classicrank.client import normalize_classicrank_lookup_name
from services.classicrank.errors import ClassicRankError
from services.common import get_embed_color
from services.context import GuildContext
from services.errors import AdminPermissionError
from services.user_characters.actions import (
    load_user_characters,
    prepare_add_user_character,
    remove_user_character,
    search_user_character_candidates,
    validate_character_name,
)
from services.user_characters.errors import UserCharactersError
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR
from utils.interactions import (
    ensure_interaction_deferred,
    get_interaction_deferred_mode,
    send_deferred_ephemeral_notice,
    send_ephemeral_followup_error,
    send_followup_view,
)
from views.common import ViewContext
from views.user_characters.character_view import CharacterView
from views.user_characters.confirm_view import CharacterRegisterConfirmView
from views.user_characters.formatting import (
    build_user_characters_list_embed,
    format_character_autocomplete_label,
    format_character_removed_message,
    format_classicrank_error_message,
    format_user_characters_error_message,
)

logger = logging.getLogger(__name__)


async def _reject_ephemeral(*, interaction: discord.Interaction, message: str) -> None:
    set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
    is_done = getattr(interaction.response, "is_done", None)
    if callable(is_done) and is_done() is True:
        await send_deferred_ephemeral_notice(
            interaction=interaction,
            message=message,
            deferred_mode=get_interaction_deferred_mode(interaction=interaction),
        )
        return
    await interaction.response.send_message(
        message,
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def handle_slash_characters_remove_autocomplete(
    *,
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    """Returns up to 25 registered character autocomplete choices for `/characters remove`."""
    try:
        ctx = GuildContext.from_interaction(interaction=interaction)
    except ValueError:
        return []

    target_id = extract_namespace_user_id(interaction=interaction, param_name="user")
    search_user: int | discord.Member | discord.User = (
        target_id if target_id is not None and target_id != interaction.user.id else interaction.user
    )
    try:
        candidates = await asyncio.wait_for(
            search_user_character_candidates(
                user=search_user,
                actor=interaction.user,
                ctx=ctx,
                query=current,
                use_cache=True,
            ),
            timeout=AUTOCOMPLETE_LOOKUP_TIMEOUT_SECONDS,
        )
    except AdminPermissionError:
        return []
    except TimeoutError as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.warning(
            "Timed out loading character autocomplete candidates for user %s in server %s",
            interaction.user.id,
            ctx.guild_id,
        )
        return []
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.warning(
            "Failed to load character autocomplete candidates for user %s in server %s",
            interaction.user.id,
            ctx.guild_id,
            exc_info=True,
        )
        return []

    return [
        app_commands.Choice(
            name=format_character_autocomplete_label(character=char),
            value=char.name,
        )
        for char in candidates
    ]


async def handle_slash_characters_view_autocomplete(
    *,
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    """Returns up to 25 registered character autocomplete choices valid for `/characters view`."""
    try:
        ctx = GuildContext.from_interaction(interaction=interaction)
    except ValueError:
        return []

    try:
        candidates = await asyncio.wait_for(
            search_user_character_candidates(
                user=interaction.user,
                query=current,
                use_cache=True,
            ),
            timeout=AUTOCOMPLETE_LOOKUP_TIMEOUT_SECONDS,
        )
    except TimeoutError as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.warning(
            "Timed out loading character view autocomplete candidates for user %s in server %s",
            interaction.user.id,
            ctx.guild_id,
        )
        return []
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.warning(
            "Failed to load character view autocomplete candidates for user %s in server %s",
            interaction.user.id,
            ctx.guild_id,
            exc_info=True,
        )
        return []

    choices: list[app_commands.Choice[str]] = []
    for char in candidates:
        try:
            normalized = normalize_classicrank_lookup_name(raw_name=char.name)
        except ClassicRankError:
            continue
        choices.append(
            app_commands.Choice(
                name=format_character_autocomplete_label(character=char),
                value=normalized,
            )
        )
    return choices


async def handle_slash_characters_add(
    *,
    interaction: discord.Interaction,
    character_name: str,
    user: discord.Member | None = None,
) -> None:
    """Registers a new character for the caller (or, for admins, a target member) via `/characters add`."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    target = user if user is not None and user.id != interaction.user.id else None
    target_user_id = target.id if target is not None else None
    raw_name = character_name
    if target is None:
        try:
            raw_name = validate_character_name(raw_name=character_name, action="add")
        except UserCharactersError as err:
            await _reject_ephemeral(
                interaction=interaction,
                message=format_user_characters_error_message(error=err),
            )
            return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction)
    try:
        prepared = await prepare_add_user_character(
            user=target if target is not None else interaction.user,
            actor=interaction.user,
            raw_name=raw_name,
            ctx=ctx,
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except AdminPermissionError:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_ephemeral_followup_error(interaction=interaction, message=ADMIN_PERMISSION_ERROR)
        return
    except UserCharactersError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_ephemeral_followup_error(
            interaction=interaction,
            message=format_user_characters_error_message(error=err, target_user_id=target_user_id),
        )
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception(
            "Failed to prepare character registration for user %s in server %s",
            target_user_id if target_user_id is not None else interaction.user.id,
            ctx.guild_id,
        )
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
        return

    view_ctx = ViewContext.from_interaction(
        interaction=interaction,
        embed_color=embed_color,
    )
    view = CharacterRegisterConfirmView(
        view_ctx=view_ctx,
        prepared=prepared,
        target_user=target,
    )
    view.message = await send_followup_view(interaction=interaction, view=view)


async def handle_slash_characters_remove(
    *,
    interaction: discord.Interaction,
    character_name: str,
    user: discord.Member | None = None,
) -> None:
    """Removes a registered character from the caller (or, for admins, a target member) via `/characters remove`."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    target = user if user is not None and user.id != interaction.user.id else None
    target_user_id = target.id if target is not None else None
    raw_name = character_name
    if target is None:
        try:
            raw_name = validate_character_name(raw_name=character_name, action="remove")
        except UserCharactersError as err:
            await _reject_ephemeral(
                interaction=interaction,
                message=format_user_characters_error_message(error=err),
            )
            return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction)
    try:
        result = await remove_user_character(
            user=target if target is not None else interaction.user,
            actor=interaction.user,
            raw_name=raw_name,
            ctx=ctx,
        )
    except AdminPermissionError:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_ephemeral_followup_error(interaction=interaction, message=ADMIN_PERMISSION_ERROR)
        return
    except UserCharactersError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_ephemeral_followup_error(
            interaction=interaction,
            message=format_user_characters_error_message(error=err, target_user_id=target_user_id),
        )
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception(
            "Failed to remove character for user %s in server %s",
            target_user_id if target_user_id is not None else interaction.user.id,
            ctx.guild_id,
        )
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
        return

    await interaction.followup.send(
        format_character_removed_message(result=result, target_user_id=target_user_id),
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def handle_slash_characters_list(
    *,
    interaction: discord.Interaction,
    user: discord.Member | None = None,
) -> None:
    """Displays a user's registered characters in oldest-first insert order via `/characters list`."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    target = user if user is not None else interaction.user
    is_self = target.id == interaction.user.id
    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction)
    try:
        snapshot = await load_user_characters(
            user=target,
            use_cache=True,
            include_classicrank=True,
            ctx=ctx,
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception(
            "Failed to load characters for target user %s in server %s",
            target.id,
            ctx.guild_id,
        )
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
        return

    embed = build_user_characters_list_embed(
        snapshot=snapshot,
        target=target,
        is_self=is_self,
        embed_color=embed_color,
    )
    await interaction.followup.send(
        embed=embed,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def handle_slash_characters_view(
    *,
    interaction: discord.Interaction,
    character_name: str,
) -> None:
    """Looks up a character on ClassicRank and displays their profile via `/characters view`."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    try:
        normalized_name = normalize_classicrank_lookup_name(raw_name=character_name)
    except ClassicRankError as err:
        await _reject_ephemeral(
            interaction=interaction,
            message=format_classicrank_error_message(error=err),
        )
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction)
    try:
        result = await lookup_classicrank_character(name=normalized_name)
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except ClassicRankError as err:
        record_classicrank_error_outcome(
            target=interaction,
            error=err,
            character_name=normalized_name,
            guild_id=ctx.guild_id,
        )
        await send_ephemeral_followup_error(
            interaction=interaction,
            message=format_classicrank_error_message(error=err),
        )
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception(
            "Failed to view ClassicRank character %r in server %s",
            normalized_name,
            ctx.guild_id,
        )
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
        return

    view = CharacterView(result=result, embed_color=embed_color)
    await interaction.followup.send(
        view=view,
        allowed_mentions=discord.AllowedMentions.none(),
    )
