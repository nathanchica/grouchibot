import logging

import discord
from discord import app_commands
from discord.ext import commands
from motor.motor_asyncio import AsyncIOMotorDatabase

from handlers.common import validate_interaction_guild
from handlers.party.common import (
    build_party_autocomplete_choices,
    send_modal_public_embed,
    send_slash_announcement_chunks,
)
from services.common import get_embed_color
from services.party.actions import (
    CreatePartyResult,
    DeletePartyResult,
    EditPartyResult,
    JoinPartyResult,
    PartyCommandScope,
    add_members_to_party,
    demote_leaders_from_party,
    get_party_self_info,
    leave_server_party,
    load_party_autocomplete_candidates,
    load_party_info_card,
    load_server_parties_page,
    prepare_party_announce,
    prepare_party_delete,
    prepare_party_edit,
    prepare_party_join,
    promote_members_to_leaders,
    remove_member_from_party,
)
from services.party.errors import PartyServiceError
from utils.constants import GENERIC_ERROR
from utils.interactions import send_ephemeral_followup_error, send_ephemeral_notice
from views.party.delete_view import PartyDeleteConfirmView
from views.party.formatting import (
    PARTY_PAGE_SIZE,
    build_party_announcement_chunks,
    build_party_notice_embed,
    format_party_deleted_message,
    format_party_edited_message,
    format_party_error_message,
    format_party_joined_message,
    format_party_leaders_demoted_message,
    format_party_leaders_promoted_message,
    format_party_left_message,
    format_party_member_removed_message,
    format_party_members_added_message,
)
from views.party.info_view import PartyInfoView
from views.party.list_view import PartyListView
from views.party.modals import CreatePartyModal, EditPartyModal, JoinPartyModal
from views.party.self_view import PartySelfView

logger = logging.getLogger(__name__)


def _resolve_interaction_guild_id(*, interaction: discord.Interaction) -> int | None:
    guild = getattr(interaction, "guild", None)
    guild_id = getattr(guild, "id", None)
    if isinstance(guild_id, int) and not isinstance(guild_id, bool):
        return guild_id
    raw_guild_id = getattr(interaction, "guild_id", None)
    if isinstance(raw_guild_id, int) and not isinstance(raw_guild_id, bool):
        return raw_guild_id
    return None


async def _edit_ephemeral_deferred_error(
    *,
    interaction: discord.Interaction,
    message: str,
) -> None:
    """Replaces an ephemeral deferred loading response with a non-pinging error message."""
    try:
        await interaction.edit_original_response(
            content=message,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException:
        guild = getattr(interaction, "guild", None)
        guild_id = getattr(guild, "id", None) or getattr(interaction, "guild_id", None)
        logger.warning(
            "Failed to edit deferred ephemeral response with error in server %s",
            guild_id,
            exc_info=True,
        )


async def handle_slash_party_alias_autocomplete(
    *,
    db: AsyncIOMotorDatabase | None,
    interaction: discord.Interaction,
    current: str,
    scope: PartyCommandScope,
) -> list[app_commands.Choice[str]]:
    """Returns up to 25 context-aware party alias autocomplete choices for the active guild."""
    guild_id = _resolve_interaction_guild_id(interaction=interaction)
    if db is None or guild_id is None:
        return []

    try:
        entries = await load_party_autocomplete_candidates(
            db=db,
            guild_id=guild_id,
            user=interaction.user,
            scope=scope,
            prefix=current,
        )
    except Exception:
        logger.warning(
            "Failed to load party autocomplete candidates (scope=%s, server=%s)",
            scope,
            guild_id,
            exc_info=True,
        )
        return []

    return build_party_autocomplete_choices(entries=entries)


async def handle_slash_party_create(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
) -> None:
    """Opens the Create Party modal and posts a public `PartyInfoView` card on submit."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    async def _on_created(submit_interaction: discord.Interaction, result: CreatePartyResult) -> None:
        guild = submit_interaction.guild
        embed_color = await get_embed_color(db=bot.db, guild_id=guild.id)
        info_view = await PartyInfoView.from_party(
            db=bot.db,
            author_id=submit_interaction.user.id,
            party=result.party,
            embed_color=embed_color,
            guild=guild,
            bot=bot,
            fallback_user=submit_interaction.user,
        )
        if submit_interaction.response.is_done() is True:
            info_view.message = await submit_interaction.followup.send(
                view=info_view,
                allowed_mentions=discord.AllowedMentions.none(),
                wait=True,
            )
            return

        await submit_interaction.response.send_message(
            view=info_view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        try:
            info_view.message = await submit_interaction.original_response()
        except discord.HTTPException:
            logger.debug("Could not capture original response for created party %s", result.party.alias)

    modal = CreatePartyModal(
        db=bot.db,
        author_id=interaction.user.id,
        on_success=_on_created,
    )
    await interaction.response.send_modal(modal)


async def handle_slash_party_join(
    *,
    db: AsyncIOMotorDatabase,
    interaction: discord.Interaction,
    alias: str,
) -> None:
    """Validates join eligibility, opens the Join Party modal, and posts a public confirmation."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    try:
        ctx = await prepare_party_join(
            db=db,
            guild_id=interaction.guild.id,
            actor=interaction.user,
            alias=alias,
        )
    except PartyServiceError as err:
        await send_ephemeral_notice(
            interaction=interaction,
            message=format_party_error_message(error=err),
        )
        return
    except Exception:
        logger.exception("Failed to prepare /party join for %r in server %s", alias, interaction.guild.id)
        await send_ephemeral_notice(interaction=interaction, message=GENERIC_ERROR)
        return

    async def _on_joined(submit_interaction: discord.Interaction, result: JoinPartyResult) -> None:
        embed_color = await get_embed_color(db=db, guild_id=submit_interaction.guild.id)
        embed = build_party_notice_embed(
            description=format_party_joined_message(result=result, actor_id=submit_interaction.user.id),
            embed_color=embed_color,
        )
        await send_modal_public_embed(interaction=submit_interaction, embed=embed)

    if ctx.party.id is None:
        raise RuntimeError(f"Party '{ctx.party.alias}' is missing _id")

    modal = JoinPartyModal(
        db=db,
        party_id=ctx.party.id,
        party_alias=ctx.party.alias,
        author_id=interaction.user.id,
        on_success=_on_joined,
    )
    await interaction.response.send_modal(modal)


async def handle_slash_party_edit(
    *,
    db: AsyncIOMotorDatabase,
    interaction: discord.Interaction,
    alias: str,
) -> None:
    """Validates leader/admin permission, opens the pre-filled Edit Party modal, and posts an update summary."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    try:
        ctx = await prepare_party_edit(
            db=db,
            guild_id=interaction.guild.id,
            actor=interaction.user,
            alias=alias,
        )
    except PartyServiceError as err:
        await send_ephemeral_notice(
            interaction=interaction,
            message=format_party_error_message(error=err),
        )
        return
    except Exception:
        logger.exception("Failed to prepare /party edit for %r in server %s", alias, interaction.guild.id)
        await send_ephemeral_notice(interaction=interaction, message=GENERIC_ERROR)
        return

    async def _on_edited(submit_interaction: discord.Interaction, result: EditPartyResult) -> None:
        embed_color = await get_embed_color(db=db, guild_id=submit_interaction.guild.id)
        embed = build_party_notice_embed(
            description=format_party_edited_message(result=result),
            embed_color=embed_color,
        )
        await send_modal_public_embed(interaction=submit_interaction, embed=embed)

    modal = EditPartyModal(
        db=db,
        party=ctx.party,
        author_id=interaction.user.id,
        on_success=_on_edited,
    )
    await interaction.response.send_modal(modal)


async def handle_slash_party_list(
    *,
    db: AsyncIOMotorDatabase,
    interaction: discord.Interaction,
) -> None:
    """Displays the public paginated list of all server parties sorted alphabetically by alias."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    await interaction.response.defer()
    try:
        data = await load_server_parties_page(
            db=db,
            guild_id=interaction.guild.id,
            page=0,
            page_size=PARTY_PAGE_SIZE,
        )
        embed_color = await get_embed_color(db=db, guild_id=interaction.guild.id)
    except PartyServiceError as err:
        await send_ephemeral_followup_error(interaction=interaction, message=format_party_error_message(error=err))
        return
    except Exception:
        logger.exception("Failed to load /party list in server %s", interaction.guild.id)
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
        return

    view = PartyListView(
        db=db,
        author_id=interaction.user.id,
        list_page=data.page,
        embed_color=embed_color,
        guild=interaction.guild,
    )
    if data.page.total_pages <= 1:
        view.stop()
    view.message = await interaction.followup.send(
        view=view,
        allowed_mentions=discord.AllowedMentions.none(),
        wait=True,
    )


async def handle_slash_party_view(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    alias: str,
) -> None:
    """Displays the public `PartyInfoView` card with leaders list and quick-action buttons."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    await interaction.response.defer()
    try:
        data = await load_party_info_card(
            db=bot.db,
            guild_id=interaction.guild.id,
            alias=alias,
            guild=interaction.guild,
            bot=bot,
        )
        embed_color = await get_embed_color(db=bot.db, guild_id=interaction.guild.id)
    except PartyServiceError as err:
        await send_ephemeral_followup_error(interaction=interaction, message=format_party_error_message(error=err))
        return
    except Exception:
        logger.exception("Failed to load /party view for %r in server %s", alias, interaction.guild.id)
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
        return

    view = PartyInfoView(
        db=bot.db,
        author_id=interaction.user.id,
        summary=data.summary,
        display_names=data.display_names,
        embed_color=embed_color,
        guild=interaction.guild,
        bot=bot,
    )
    view.message = await interaction.followup.send(
        view=view,
        allowed_mentions=discord.AllowedMentions.none(),
        wait=True,
    )


async def handle_slash_party_leave(
    *,
    db: AsyncIOMotorDatabase,
    interaction: discord.Interaction,
    alias: str,
) -> None:
    """Removes the caller from `<alias>` and posts a public non-pinging confirmation."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    await interaction.response.defer()
    try:
        result = await leave_server_party(
            db=db,
            guild_id=interaction.guild.id,
            actor_id=interaction.user.id,
            alias=alias,
        )
        embed_color = await get_embed_color(db=db, guild_id=interaction.guild.id)
    except PartyServiceError as err:
        await send_ephemeral_followup_error(interaction=interaction, message=format_party_error_message(error=err))
        return
    except Exception:
        logger.exception("Failed to process /party leave for %r in server %s", alias, interaction.guild.id)
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
        return

    embed = build_party_notice_embed(
        description=format_party_left_message(result=result, actor_id=interaction.user.id),
        embed_color=embed_color,
    )
    await interaction.followup.send(
        embed=embed,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def handle_slash_party_add(
    *,
    db: AsyncIOMotorDatabase,
    interaction: discord.Interaction,
    alias: str,
    user: discord.Member,
) -> None:
    """Adds a server member as a permanent party member (leader/admin only)."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    await interaction.response.defer()
    try:
        outcome = await add_members_to_party(
            db=db,
            guild_id=interaction.guild.id,
            actor=interaction.user,
            targets=(user,),
            alias=alias,
        )
        embed_color = await get_embed_color(db=db, guild_id=interaction.guild.id)
    except PartyServiceError as err:
        await send_ephemeral_followup_error(interaction=interaction, message=format_party_error_message(error=err))
        return
    except Exception:
        logger.exception("Failed to process /party add for %r in server %s", alias, interaction.guild.id)
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
        return

    embed = build_party_notice_embed(
        description=format_party_members_added_message(outcome=outcome),
        embed_color=embed_color,
    )
    await interaction.followup.send(
        embed=embed,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def handle_slash_party_remove(
    *,
    db: AsyncIOMotorDatabase,
    interaction: discord.Interaction,
    alias: str,
    user: discord.User,
) -> None:
    """Removes a user (including departed guild members) from `<alias>` (leader/admin only)."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    await interaction.response.defer()
    try:
        result = await remove_member_from_party(
            db=db,
            guild_id=interaction.guild.id,
            actor=interaction.user,
            target=user,
            alias=alias,
        )
        embed_color = await get_embed_color(db=db, guild_id=interaction.guild.id)
    except PartyServiceError as err:
        await send_ephemeral_followup_error(interaction=interaction, message=format_party_error_message(error=err))
        return
    except Exception:
        logger.exception("Failed to process /party remove for %r in server %s", alias, interaction.guild.id)
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
        return

    embed = build_party_notice_embed(
        description=format_party_member_removed_message(result=result),
        embed_color=embed_color,
    )
    await interaction.followup.send(
        embed=embed,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def handle_slash_party_promote(
    *,
    db: AsyncIOMotorDatabase,
    interaction: discord.Interaction,
    alias: str,
    user: discord.Member,
) -> None:
    """Promotes a permanent party member to party leader (leader/admin only)."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    await interaction.response.defer()
    try:
        outcome = await promote_members_to_leaders(
            db=db,
            guild_id=interaction.guild.id,
            actor=interaction.user,
            targets=(user,),
            alias=alias,
        )
        embed_color = await get_embed_color(db=db, guild_id=interaction.guild.id)
    except PartyServiceError as err:
        await send_ephemeral_followup_error(interaction=interaction, message=format_party_error_message(error=err))
        return
    except Exception:
        logger.exception("Failed to process /party promote for %r in server %s", alias, interaction.guild.id)
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
        return

    embed = build_party_notice_embed(
        description=format_party_leaders_promoted_message(outcome=outcome),
        embed_color=embed_color,
    )
    await interaction.followup.send(
        embed=embed,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def handle_slash_party_demote(
    *,
    db: AsyncIOMotorDatabase,
    interaction: discord.Interaction,
    alias: str,
    user: discord.User,
) -> None:
    """Demotes a party leader back to a regular member (leader/admin only)."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    await interaction.response.defer()
    try:
        outcome = await demote_leaders_from_party(
            db=db,
            guild_id=interaction.guild.id,
            actor=interaction.user,
            targets=(user,),
            alias=alias,
        )
        embed_color = await get_embed_color(db=db, guild_id=interaction.guild.id)
    except PartyServiceError as err:
        await send_ephemeral_followup_error(interaction=interaction, message=format_party_error_message(error=err))
        return
    except Exception:
        logger.exception("Failed to process /party demote for %r in server %s", alias, interaction.guild.id)
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
        return

    embed = build_party_notice_embed(
        description=format_party_leaders_demoted_message(outcome=outcome),
        embed_color=embed_color,
    )
    await interaction.followup.send(
        embed=embed,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def handle_slash_party_announce(
    *,
    db: AsyncIOMotorDatabase,
    interaction: discord.Interaction,
    alias: str,
    message: str,
) -> None:
    """Sends a public announcement mentioning all members of `<alias>` across chunked messages."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    await interaction.response.defer()
    try:
        result = await prepare_party_announce(
            db=db,
            guild_id=interaction.guild.id,
            actor_id=interaction.user.id,
            alias=alias,
            message=message,
            guild=interaction.guild,
        )
    except PartyServiceError as err:
        await send_ephemeral_followup_error(interaction=interaction, message=format_party_error_message(error=err))
        return
    except Exception:
        logger.exception("Failed to prepare /party announce for %r in server %s", alias, interaction.guild.id)
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
        return

    chunks = build_party_announcement_chunks(
        alias=result.party.alias,
        actor_id=result.actor_id,
        message=result.message,
        member_user_ids=result.member_user_ids,
    )
    delivered = await send_slash_announcement_chunks(interaction=interaction, chunks=chunks)
    if not delivered:
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)


async def handle_slash_party_self(
    *,
    db: AsyncIOMotorDatabase,
    interaction: discord.Interaction,
    alias: str,
) -> None:
    """Sends an ephemeral `PartySelfView` card with the caller's membership details and edit button."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    await interaction.response.defer(ephemeral=True)
    try:
        self_info = await get_party_self_info(
            db=db,
            guild_id=interaction.guild.id,
            actor_id=interaction.user.id,
            alias=alias,
        )
        embed_color = await get_embed_color(db=db, guild_id=interaction.guild.id)
    except PartyServiceError as err:
        await _edit_ephemeral_deferred_error(
            interaction=interaction,
            message=format_party_error_message(error=err),
        )
        return
    except Exception:
        logger.exception("Failed to load /party self for %r in server %s", alias, interaction.guild.id)
        await _edit_ephemeral_deferred_error(interaction=interaction, message=GENERIC_ERROR)
        return

    view = PartySelfView(
        db=db,
        author_id=interaction.user.id,
        self_info=self_info,
        user=interaction.user,
        embed_color=embed_color,
        is_ephemeral=True,
        interaction=interaction,
    )
    await interaction.edit_original_response(view=view)


async def handle_slash_party_delete(
    *,
    db: AsyncIOMotorDatabase,
    interaction: discord.Interaction,
    alias: str,
) -> None:
    """Sends an ephemeral delete confirmation view and posts a public summary on confirmation."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    await interaction.response.defer(ephemeral=True)
    try:
        delete_ctx = await prepare_party_delete(
            db=db,
            guild_id=interaction.guild.id,
            actor=interaction.user,
            alias=alias,
        )
        embed_color = await get_embed_color(db=db, guild_id=interaction.guild.id)
    except PartyServiceError as err:
        await _edit_ephemeral_deferred_error(
            interaction=interaction,
            message=format_party_error_message(error=err),
        )
        return
    except Exception:
        logger.exception("Failed to prepare /party delete for %r in server %s", alias, interaction.guild.id)
        await _edit_ephemeral_deferred_error(interaction=interaction, message=GENERIC_ERROR)
        return

    async def _on_confirmed(confirm_interaction: discord.Interaction, result: DeletePartyResult) -> None:
        embed = build_party_notice_embed(
            description=format_party_deleted_message(party=result.party),
            embed_color=embed_color,
        )
        try:
            await confirm_interaction.followup.send(
                embed=embed,
                ephemeral=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            logger.warning(
                "Failed to post public party delete confirmation for %s in server %s",
                result.party.alias,
                getattr(confirm_interaction.guild, "id", None),
                exc_info=True,
            )

    view = PartyDeleteConfirmView(
        db=db,
        author_id=interaction.user.id,
        party=delete_ctx.party,
        embed_color=embed_color,
        is_ephemeral=True,
        interaction=interaction,
        on_confirmed=_on_confirmed,
    )
    await interaction.edit_original_response(view=view)
