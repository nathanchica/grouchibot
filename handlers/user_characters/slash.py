import logging

import discord
from discord import app_commands

from data.metrics.constants import MetricOutcome
from domain.classicrank.errors import ClassicRankError
from domain.classicrank.normalization import normalize_classicrank_lookup_name
from domain.errors import AdminPermissionError
from domain.user_characters.errors import UserCharactersError
from domain.user_characters.rules import require_character_name
from handlers.common import (
    extract_namespace_user_id,
    mark_command_error_outcome,
    run_guild_autocomplete_lookup,
    set_command_metric_outcome,
    validate_interaction_guild,
)
from handlers.user_characters.common import record_classicrank_error_outcome
from services.classicrank.actions import lookup_classicrank_character
from services.common import get_embed_color
from services.context import GuildContext
from services.user_characters.actions import (
    load_server_characters,
    load_unregistered_server_members,
    load_user_characters,
    lookup_server_character_owner,
    prepare_add_user_character,
    remove_user_character,
    search_user_character_candidates,
)
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR
from utils.interactions import (
    edit_ephemeral_deferred_error,
    edit_original_view,
    ensure_interaction_deferred,
    get_interaction_deferred_mode,
    send_deferred_ephemeral_notice,
    send_deferred_error,
    send_ephemeral_followup_error,
    send_followup_view,
)
from views.context import ViewContext
from views.user_characters.character_view import CharacterView
from views.user_characters.confirm_view import CharacterRegisterConfirmView
from views.user_characters.formatting import (
    build_user_characters_list_embed,
    format_character_autocomplete_label,
    format_character_removed_message,
    format_character_who_message,
    format_classicrank_error_message,
    format_user_characters_error_message,
)
from views.user_characters.list_view import build_server_characters_list_view
from views.user_characters.noreg_view import UnregisteredMembersListView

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
    target_id = extract_namespace_user_id(interaction=interaction, param_name="user")
    search_user: int | discord.Member | discord.User = (
        target_id if target_id is not None and target_id != interaction.user.id else interaction.user
    )
    candidates = await run_guild_autocomplete_lookup(
        interaction=interaction,
        log=logger,
        description=lambda ctx: (
            f"character autocomplete candidates for user {interaction.user.id} in server {ctx.guild_id}"
        ),
        loader=lambda ctx: search_user_character_candidates(
            user=search_user,
            actor=interaction.user,
            ctx=ctx,
            query=current,
            use_cache=True,
        ),
        ignored_exceptions=(AdminPermissionError,),
    )
    if candidates is None:
        return []

    return [
        app_commands.Choice(
            name=format_character_autocomplete_label(character=char),
            value=char.name,
        )
        for char in candidates
    ]


def _try_normalize_classicrank_lookup_name(*, raw_name: str) -> str | None:
    """Normalizes a character name for ClassicRank lookup, returning None when invalid."""
    try:
        return normalize_classicrank_lookup_name(raw_name=raw_name)
    except ClassicRankError:
        return None


async def handle_slash_characters_view_autocomplete(
    *,
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    """Returns up to 25 character autocomplete choices valid for `/characters view`."""
    # Phase 1: Look up the caller's registered characters within the guild autocomplete timeout budget.
    candidates = await run_guild_autocomplete_lookup(
        interaction=interaction,
        log=logger,
        description=lambda ctx: (
            f"character view autocomplete candidates for user {interaction.user.id} in server {ctx.guild_id}"
        ),
        loader=lambda _ctx: search_user_character_candidates(
            user=interaction.user,
            query=current,
            use_cache=True,
        ),
    )
    if candidates is None:
        return []

    # Phase 2: Keep only registered names that are valid for ClassicRank URLs (for example, no spaces).
    choices: list[app_commands.Choice[str]] = []
    for char in candidates:
        normalized = _try_normalize_classicrank_lookup_name(raw_name=char.name)
        if normalized is None:
            continue
        choices.append(
            app_commands.Choice(
                name=format_character_autocomplete_label(character=char),
                value=normalized,
            )
        )

    # Fallback: When no registered character matches, echo valid typed text so users can look up any player.
    if not choices:
        normalized_current = _try_normalize_classicrank_lookup_name(raw_name=current)
        if normalized_current is not None:
            return [app_commands.Choice(name=normalized_current, value=normalized_current)]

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
            raw_name = require_character_name(raw_name=character_name, action="add")
        except UserCharactersError as err:
            await _reject_ephemeral(
                interaction=interaction,
                message=format_user_characters_error_message(error=err),
            )
            return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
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
        await edit_ephemeral_deferred_error(interaction=interaction, message=ADMIN_PERMISSION_ERROR)
        return
    except UserCharactersError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await edit_ephemeral_deferred_error(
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
        await edit_ephemeral_deferred_error(interaction=interaction, message=GENERIC_ERROR)
        return

    view_ctx = ViewContext.from_interaction(
        interaction=interaction,
        embed_color=embed_color,
    )
    view = CharacterRegisterConfirmView(
        view_ctx=view_ctx,
        prepared=prepared,
        is_ephemeral=True,
        interaction=interaction,
        target_user=target,
    )
    await edit_original_view(interaction=interaction, view=view)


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
            raw_name = require_character_name(raw_name=character_name, action="remove")
        except UserCharactersError as err:
            await _reject_ephemeral(
                interaction=interaction,
                message=format_user_characters_error_message(error=err),
            )
            return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
    try:
        result = await remove_user_character(
            user=target if target is not None else interaction.user,
            actor=interaction.user,
            raw_name=raw_name,
            ctx=ctx,
        )
    except AdminPermissionError:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await edit_ephemeral_deferred_error(interaction=interaction, message=ADMIN_PERMISSION_ERROR)
        return
    except UserCharactersError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await edit_ephemeral_deferred_error(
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
        await edit_ephemeral_deferred_error(interaction=interaction, message=GENERIC_ERROR)
        return

    await interaction.edit_original_response(
        content=format_character_removed_message(result=result, target_user_id=target_user_id),
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def handle_slash_characters_list(
    *,
    interaction: discord.Interaction,
    user: discord.Member | None = None,
) -> None:
    """Lists all registered characters in the server, or a single member's characters when `user` is provided."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction)

    # Branch 1: No target user specified -> show paginated server-wide character roster ordered by level.
    if user is None:
        try:
            server_snapshot = await load_server_characters(ctx=ctx)
            embed_color = await get_embed_color(guild_id=ctx.guild_id)
        except Exception as err:
            mark_command_error_outcome(target=interaction, exc=err)
            logger.exception("Failed to load server characters in server %s", ctx.guild_id)
            await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
            return

        view_ctx = ViewContext.from_interaction(
            interaction=interaction,
            embed_color=embed_color,
        )
        view = build_server_characters_list_view(
            view_ctx=view_ctx,
            snapshot=server_snapshot,
        )
        view.message = await send_followup_view(interaction=interaction, view=view)
        return

    # Branch 2: Specific target user provided -> show that member's registered characters in insert order.
    is_self = user.id == interaction.user.id
    try:
        snapshot = await load_user_characters(
            user=user,
            use_cache=True,
            include_classicrank=True,
            ctx=ctx,
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception(
            "Failed to load characters for target user %s in server %s",
            user.id,
            ctx.guild_id,
        )
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
        return

    embed = build_user_characters_list_embed(
        snapshot=snapshot,
        target=user,
        is_self=is_self,
        embed_color=embed_color,
    )
    await interaction.followup.send(
        embed=embed,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def handle_slash_characters_noreg(
    *,
    interaction: discord.Interaction,
    role: discord.Role | None = None,
    public: bool = False,
) -> None:
    """Lists server members without a registered character, optionally filtered by `role`."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    is_ephemeral = not public
    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=is_ephemeral)
    try:
        snapshot = await load_unregistered_server_members(
            ctx=ctx,
            actor=interaction.user,
            role=role,
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except AdminPermissionError:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_deferred_error(
            interaction=interaction,
            message=ADMIN_PERMISSION_ERROR,
            is_ephemeral=is_ephemeral,
        )
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception("Failed to load unregistered server members in server %s", ctx.guild_id)
        await send_deferred_error(
            interaction=interaction,
            message=GENERIC_ERROR,
            is_ephemeral=is_ephemeral,
        )
        return

    view_ctx = ViewContext.from_interaction(
        interaction=interaction,
        embed_color=embed_color,
    )
    view = UnregisteredMembersListView(
        view_ctx=view_ctx,
        snapshot=snapshot,
        is_ephemeral=is_ephemeral,
        interaction=interaction if is_ephemeral else None,
    )
    if is_ephemeral:
        await edit_original_view(interaction=interaction, view=view)
        return
    view.message = await send_followup_view(interaction=interaction, view=view)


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


async def handle_slash_characters_who(
    *,
    interaction: discord.Interaction,
    character_name: str,
    public: bool = False,
) -> None:
    """Looks up which server member owns a registered character via `/characters who`."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    # Validate before proceeding so empty or overlong names fail ephemerally without querying the DB
    # (GrouchiCommandTree has already deferred according to EPHEMERAL_UNLESS_PUBLIC).
    try:
        validated_name = require_character_name(raw_name=character_name, action="who")
    except UserCharactersError as err:
        await _reject_ephemeral(
            interaction=interaction,
            message=format_user_characters_error_message(error=err),
        )
        return

    is_ephemeral = not public
    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=is_ephemeral)
    try:
        result = await lookup_server_character_owner(ctx=ctx, raw_name=validated_name)
    except UserCharactersError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_deferred_error(
            interaction=interaction,
            message=format_user_characters_error_message(error=err),
            is_ephemeral=is_ephemeral,
        )
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception(
            "Failed to look up character owner for %r in server %s",
            validated_name,
            ctx.guild_id,
        )
        await send_deferred_error(
            interaction=interaction,
            message=GENERIC_ERROR,
            is_ephemeral=is_ephemeral,
        )
        return

    message = format_character_who_message(result=result)
    if is_ephemeral:
        await interaction.edit_original_response(
            content=message,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return
    await interaction.followup.send(
        message,
        allowed_mentions=discord.AllowedMentions.none(),
    )
