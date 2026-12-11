import logging

import discord
from discord import app_commands

from data.metrics.constants import MetricOutcome
from handlers.common import (
    mark_command_error_outcome,
    set_command_metric_outcome,
    validate_interaction_guild,
)
from handlers.user_characters.common import record_classicrank_error_outcome
from services.classicrank.actions import lookup_classicrank_character
from services.classicrank.client import normalize_classicrank_lookup_name
from services.classicrank.errors import ClassicRankError
from services.common import authorize_server_admin, get_embed_color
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
from utils.interactions import send_ephemeral_followup_error
from utils.user import is_bot_or_system_user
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
    await interaction.response.send_message(
        message,
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def _resolve_slash_target(
    *,
    interaction: discord.Interaction,
    user: discord.Member | None,
    action: str,
) -> tuple[bool, discord.Member | None]:
    """Validates the optional admin `user` argument.

    The actor is authorized first so non-admins never see target-specific validation results.
    Returns `(ok, target)`. `target` is None for the self path. When `ok` is False a rejection reply was sent.
    """
    if user is None or user.id == interaction.user.id:
        return True, None

    try:
        await authorize_server_admin(guild_id=interaction.guild_id, user=interaction.user)
    except AdminPermissionError:
        await _reject_ephemeral(interaction=interaction, message=ADMIN_PERMISSION_ERROR)
        return False, None

    if not isinstance(user, discord.Member):
        await _reject_ephemeral(
            interaction=interaction,
            message=format_user_characters_error_message(
                error=UserCharactersError.member_not_found(user_id=user.id, action=action),
            ),
        )
        return False, None

    if is_bot_or_system_user(user):
        await _reject_ephemeral(
            interaction=interaction,
            message=format_user_characters_error_message(
                error=UserCharactersError.target_bot(user_id=user.id, action=action),
            ),
        )
        return False, None

    return True, user


def _autocomplete_target_id(*, interaction: discord.Interaction) -> int | None:
    namespace = getattr(interaction, "namespace", None)
    raw = getattr(namespace, "user", None)
    raw_id = getattr(raw, "id", raw)
    if isinstance(raw_id, bool):
        return None
    if isinstance(raw_id, int):
        return raw_id
    if isinstance(raw_id, str) and raw_id.isdigit():
        return int(raw_id)
    return None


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

    try:
        target_id = _autocomplete_target_id(interaction=interaction)
        search_user: int | discord.Member | discord.User = interaction.user
        if target_id is not None and target_id != interaction.user.id:
            try:
                await authorize_server_admin(guild_id=ctx.guild_id, user=interaction.user)
            except AdminPermissionError:
                return []
            search_user = target_id
        candidates = await search_user_character_candidates(
            user=search_user,
            query=current,
            use_cache=True,
        )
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
        candidates = await search_user_character_candidates(
            user=interaction.user,
            query=current,
            use_cache=True,
        )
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

    ok, target = await _resolve_slash_target(interaction=interaction, user=user, action="admin_add")
    if not ok:
        return
    target_user_id = target.id if target is not None else None

    try:
        normalized_name = validate_character_name(raw_name=character_name, action="add")
    except UserCharactersError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await interaction.response.send_message(
            format_user_characters_error_message(error=err),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await interaction.response.defer()
    try:
        prepared = await prepare_add_user_character(
            user=target if target is not None else interaction.user,
            raw_name=normalized_name,
            ctx=ctx,
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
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
            interaction.user.id,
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
    try:
        view.message = await interaction.followup.send(
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
            wait=True,
        )
    except Exception:
        view.stop()
        raise


async def handle_slash_characters_remove(
    *,
    interaction: discord.Interaction,
    character_name: str,
    user: discord.Member | None = None,
) -> None:
    """Removes a registered character from the caller (or, for admins, a target member) via `/characters remove`."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    ok, target = await _resolve_slash_target(interaction=interaction, user=user, action="admin_remove")
    if not ok:
        return
    target_user_id = target.id if target is not None else None

    try:
        normalized_name = validate_character_name(raw_name=character_name, action="remove")
    except UserCharactersError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await interaction.response.send_message(
            format_user_characters_error_message(error=err),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await interaction.response.defer()
    try:
        result = await remove_user_character(
            user=target if target is not None else interaction.user,
            raw_name=normalized_name,
            ctx=ctx,
        )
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
            interaction.user.id,
            ctx.guild_id,
        )
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
        return

    if target is not None:
        logger.info(
            "Admin %s removed character %r from user %s in server %s",
            interaction.user.id,
            result.character.name,
            target.id,
            ctx.guild_id,
        )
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
    await interaction.response.defer()
    try:
        snapshot = await load_user_characters(
            user=target,
            use_cache=False,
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
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await interaction.response.send_message(
            format_classicrank_error_message(error=err),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await interaction.response.defer()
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
