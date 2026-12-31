import logging

import discord
from discord import app_commands
from discord.ext import commands

from data.metrics.constants import MetricOutcome
from handlers.common import (
    extract_namespace_user_id,
    mark_command_error_outcome,
    run_guild_autocomplete_lookup,
    set_command_metric_outcome,
    validate_interaction_guild,
)
from handlers.party.common import (
    build_party_autocomplete_choices,
    send_modal_public_embed,
)
from services.availability.errors import AvailabilityError
from services.common import get_embed_color
from services.context import GuildContext
from services.party.availability import load_party_availability
from services.party.errors import PartyError
from services.party.members import (
    add_members_to_party,
    demote_leaders_from_party,
    get_party_self_info,
    leave_server_party,
    promote_members_to_leaders,
    remove_member_from_party,
)
from services.party.move import move_member_between_parties
from services.party.mutations import prepare_party_channel_edit, prepare_party_delete, prepare_party_edit
from services.party.queries import (
    load_party_autocomplete_candidates,
    load_party_info_card,
    load_server_parties_page,
)
from services.party.types import (
    AddPartyMembersOutcome,
    CreatePartyResult,
    DeletePartyResult,
    EditPartyResult,
    JoinPartyResult,
    PartyByAlias,
    PartyCommandScope,
)
from services.party.validation import validate_party_alias
from utils.constants import GENERIC_ERROR
from utils.interactions import (
    edit_ephemeral_deferred_error,
    edit_original_view,
    ensure_interaction_deferred,
    send_ephemeral_followup_error,
    send_ephemeral_notice,
    send_followup_view,
)
from views.availability.formatting import format_availability_error_message
from views.context import ViewContext
from views.party.availability_view import PartyAvailabilityView
from views.party.channel_view import PartyChannelEditView
from views.party.delete_view import PartyDeleteConfirmView
from views.party.formatting import (
    PARTY_PAGE_SIZE,
    build_party_notice_embed,
    format_party_deleted_message,
    format_party_edited_message,
    format_party_error_message,
    format_party_joined_message,
    format_party_leaders_demoted_message,
    format_party_leaders_promoted_message,
    format_party_left_message,
    format_party_member_moved_message,
    format_party_member_removed_message,
    format_party_members_added_message,
    format_party_role_warnings,
)
from views.party.info_view import PartyInfoView
from views.party.launcher_view import PartyLauncherView
from views.party.list_view import PartyListView
from views.party.modals import AddPartyMembersModal, CreatePartyModal, JoinPartyModal
from views.party.self_view import PartySelfView

logger = logging.getLogger(__name__)


async def handle_slash_party_alias_autocomplete(
    *,
    interaction: discord.Interaction,
    current: str,
    scope: PartyCommandScope,
    member_user_id: int | None = None,
    exclude_alias: str | None = None,
) -> list[app_commands.Choice[str]]:
    """Returns up to 25 context-aware party alias autocomplete choices for the active guild."""
    normalized_exclude = exclude_alias.strip().lower() if exclude_alias is not None else ""
    entries = await run_guild_autocomplete_lookup(
        interaction=interaction,
        log=logger,
        description=lambda ctx: f"party autocomplete candidates (scope={scope}, server={ctx.guild_id})",
        loader=lambda ctx: load_party_autocomplete_candidates(
            ctx=ctx,
            user=interaction.user,
            scope=scope,
            prefix=current,
            member_user_id=member_user_id,
            exclude_alias=normalized_exclude or None,
        ),
    )
    if entries is None:
        return []

    return build_party_autocomplete_choices(entries=entries)


def _extract_namespace_alias(*, interaction: discord.Interaction, param_name: str) -> str | None:
    raw = getattr(getattr(interaction, "namespace", None), param_name, None)
    if isinstance(raw, str):
        stripped = raw.strip().lower()
        return stripped or None
    return None


async def handle_slash_party_move_from_autocomplete(
    *,
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    """Returns `from_party` autocomplete choices scoped to the selected `user`, excluding `to_party`."""
    target_user_id = extract_namespace_user_id(interaction=interaction, param_name="user")
    excluded_to = _extract_namespace_alias(interaction=interaction, param_name="to_party")
    if target_user_id is not None:
        return await handle_slash_party_alias_autocomplete(
            interaction=interaction,
            current=current,
            scope="member",
            member_user_id=target_user_id,
            exclude_alias=excluded_to,
        )
    return await handle_slash_party_alias_autocomplete(
        interaction=interaction,
        current=current,
        scope="all",
        exclude_alias=excluded_to,
    )


async def handle_slash_party_move_to_autocomplete(
    *,
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    """Returns `to_party` autocomplete choices scoped to leader/admin parties, excluding `from_party`."""
    excluded_from = _extract_namespace_alias(interaction=interaction, param_name="from_party")
    return await handle_slash_party_alias_autocomplete(
        interaction=interaction,
        current=current,
        scope="leader_or_admin",
        exclude_alias=excluded_from,
    )


async def handle_slash_party_create(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
) -> None:
    """Opens the Create Party modal and posts a public `PartyInfoView` card on submit."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    async def _on_created(submit_interaction: discord.Interaction, result: CreatePartyResult) -> None:
        guild_id = submit_interaction.guild.id if submit_interaction.guild is not None else submit_interaction.guild_id
        embed_color = await get_embed_color(guild_id=guild_id)
        view_ctx = ViewContext.from_interaction(
            interaction=submit_interaction,
            embed_color=embed_color,
            bot=bot,
        )
        info_view = await PartyInfoView.from_party(
            view_ctx=view_ctx,
            party=result.party,
            fallback_user=submit_interaction.user,
        )
        if submit_interaction.response.is_done() is True:
            info_view.message = await send_followup_view(
                interaction=submit_interaction,
                view=info_view,
            )
        else:
            try:
                await submit_interaction.response.send_message(
                    view=info_view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except Exception:
                info_view.stop()
                raise
            try:
                info_view.message = await submit_interaction.original_response()
            except discord.HTTPException:
                logger.debug("Could not capture original response for created party %s", result.party.alias)

        warning_text = format_party_role_warnings(warnings=result.role_warnings)
        if warning_text is not None:
            await send_ephemeral_notice(interaction=submit_interaction, message=warning_text)

    modal = CreatePartyModal(
        author_id=interaction.user.id,
        on_success=_on_created,
        response_mode="public_message",
    )
    await interaction.response.send_modal(modal)


async def handle_slash_party_join(
    *,
    interaction: discord.Interaction,
    alias: str,
) -> None:
    """Validates the party alias synchronously, opens the Join Party modal, and posts a public confirmation."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    try:
        validated_alias = validate_party_alias(alias=alias)
    except PartyError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_ephemeral_notice(
            interaction=interaction,
            message=format_party_error_message(error=err),
        )
        return

    async def _on_joined(submit_interaction: discord.Interaction, result: JoinPartyResult) -> None:
        guild_id = submit_interaction.guild.id if submit_interaction.guild is not None else submit_interaction.guild_id
        embed_color = await get_embed_color(guild_id=guild_id)
        embed = build_party_notice_embed(
            description=format_party_joined_message(result=result, actor_id=submit_interaction.user.id),
            embed_color=embed_color,
        )
        await send_modal_public_embed(interaction=submit_interaction, embed=embed)

    modal = JoinPartyModal(
        party=PartyByAlias(validated_alias),
        party_alias=validated_alias,
        author_id=interaction.user.id,
        on_success=_on_joined,
        response_mode="public_message",
    )
    await interaction.response.send_modal(modal)


async def handle_slash_party_edit(
    *,
    interaction: discord.Interaction,
    alias: str,
) -> None:
    """Prompts ephemerally to open the pre-filled Edit Party modal and posts a public summary on submit."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
    try:
        edit_ctx = await prepare_party_edit(
            ctx=ctx,
            actor=interaction.user,
            party=PartyByAlias(alias),
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except PartyError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await edit_ephemeral_deferred_error(
            interaction=interaction,
            message=format_party_error_message(error=err),
        )
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception("Failed to prepare /party edit for %r in server %s", alias, ctx.guild_id)
        await edit_ephemeral_deferred_error(interaction=interaction, message=GENERIC_ERROR)
        return

    async def _on_edited(submit_interaction: discord.Interaction, result: EditPartyResult) -> None:
        embed = build_party_notice_embed(
            description=format_party_edited_message(result=result),
            embed_color=embed_color,
        )
        try:
            await submit_interaction.followup.send(
                embed=embed,
                ephemeral=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            logger.warning(
                "Failed to post public party edit summary for %s in server %s",
                result.party.alias,
                getattr(submit_interaction.guild, "id", None),
                exc_info=True,
            )

    view_ctx = ViewContext.from_interaction(
        interaction=interaction,
        embed_color=embed_color,
    )
    view = PartyLauncherView.for_edit(
        view_ctx=view_ctx,
        party=edit_ctx.party,
        is_ephemeral=True,
        interaction=interaction,
        show_delete_button=False,
        on_edit_submitted=_on_edited,
    )
    await edit_original_view(interaction=interaction, view=view)


async def handle_slash_party_list(
    *,
    interaction: discord.Interaction,
) -> None:
    """Displays the public paginated list of all server parties sorted alphabetically by alias."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction)
    try:
        data = await load_server_parties_page(
            ctx=ctx,
            page=0,
            page_size=PARTY_PAGE_SIZE,
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except PartyError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_ephemeral_followup_error(interaction=interaction, message=format_party_error_message(error=err))
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception("Failed to load /party list in server %s", ctx.guild_id)
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
        return

    view_ctx = ViewContext.from_interaction(
        interaction=interaction,
        embed_color=embed_color,
    )
    view = PartyListView(
        view_ctx=view_ctx,
        list_page=data.page,
    )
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

    ctx = GuildContext.from_interaction(interaction=interaction, bot=bot)
    await ensure_interaction_deferred(interaction=interaction)
    try:
        data = await load_party_info_card(
            ctx=ctx,
            party=PartyByAlias(alias),
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except PartyError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_ephemeral_followup_error(interaction=interaction, message=format_party_error_message(error=err))
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception("Failed to load /party view for %r in server %s", alias, ctx.guild_id)
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
        return

    view_ctx = ViewContext.from_interaction(
        interaction=interaction,
        embed_color=embed_color,
        bot=bot,
    )
    view = PartyInfoView(
        view_ctx=view_ctx,
        summary=data.summary,
        display_names=data.display_names,
    )
    view.message = await interaction.followup.send(
        view=view,
        allowed_mentions=discord.AllowedMentions.none(),
        wait=True,
    )
    warning_text = format_party_role_warnings(warnings=data.role_warnings)
    if warning_text is not None:
        await send_ephemeral_notice(interaction=interaction, message=warning_text)


async def handle_slash_party_availability(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    alias: str,
    when: str | None = None,
) -> None:
    """Displays active members of `<alias>` available at `when` (defaulting to now)."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    ctx = GuildContext.from_interaction(interaction=interaction, bot=bot)
    await ensure_interaction_deferred(interaction=interaction)
    try:
        result = await load_party_availability(
            ctx=ctx,
            requester=interaction.user,
            party=PartyByAlias(alias),
            raw_when=when,
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except PartyError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_ephemeral_followup_error(interaction=interaction, message=format_party_error_message(error=err))
        return
    except AvailabilityError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_ephemeral_followup_error(
            interaction=interaction,
            message=format_availability_error_message(error=err),
        )
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception("Failed to load /party availability for %r in server %s", alias, ctx.guild_id)
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
        return

    view_ctx = ViewContext.from_interaction(
        interaction=interaction,
        embed_color=embed_color,
        bot=bot,
    )
    view = PartyAvailabilityView(
        view_ctx=view_ctx,
        result=result,
    )
    view.message = await interaction.followup.send(
        view=view,
        allowed_mentions=discord.AllowedMentions.none(),
        wait=True,
    )
    warning_text = format_party_role_warnings(warnings=result.role_warnings)
    if warning_text is not None:
        await send_ephemeral_notice(interaction=interaction, message=warning_text)


async def handle_slash_party_leave(
    *,
    interaction: discord.Interaction,
    alias: str,
) -> None:
    """Removes the caller from `<alias>` and posts a public non-pinging confirmation."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction)
    try:
        result = await leave_server_party(
            ctx=ctx,
            actor=interaction.user,
            party=PartyByAlias(alias),
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except PartyError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_ephemeral_followup_error(interaction=interaction, message=format_party_error_message(error=err))
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception("Failed to process /party leave for %r in server %s", alias, ctx.guild_id)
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
    interaction: discord.Interaction,
    alias: str,
    user: discord.Member | None = None,
) -> None:
    """Opens the multi-user Add Members modal when `user` is omitted, or immediately adds `user` permanently."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    if user is None:
        try:
            validated_alias = validate_party_alias(alias=alias)
        except PartyError as err:
            set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_party_error_message(error=err),
            )
            return

        async def _on_added(submit_interaction: discord.Interaction, outcome: AddPartyMembersOutcome) -> None:
            guild_id = (
                submit_interaction.guild.id if submit_interaction.guild is not None else submit_interaction.guild_id
            )
            embed_color = await get_embed_color(guild_id=guild_id)
            embed = build_party_notice_embed(
                description=format_party_members_added_message(outcome=outcome),
                embed_color=embed_color,
            )
            await send_modal_public_embed(interaction=submit_interaction, embed=embed)

        modal = AddPartyMembersModal(
            party=PartyByAlias(validated_alias),
            party_alias=validated_alias,
            author_id=interaction.user.id,
            on_success=_on_added,
            response_mode="public_message",
        )
        await interaction.response.send_modal(modal)
        return

    await ensure_interaction_deferred(interaction=interaction)
    try:
        outcome = await add_members_to_party(
            ctx=ctx,
            actor=interaction.user,
            party=PartyByAlias(alias),
            targets=(user,),
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except PartyError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_ephemeral_followup_error(interaction=interaction, message=format_party_error_message(error=err))
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception("Failed to process /party add for %r in server %s", alias, ctx.guild_id)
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
    interaction: discord.Interaction,
    alias: str,
    user: discord.User,
) -> None:
    """Removes a user (including departed guild members) from `<alias>` (leader/admin only)."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction)
    try:
        result = await remove_member_from_party(
            ctx=ctx,
            actor=interaction.user,
            party=PartyByAlias(alias),
            target=user,
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except PartyError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_ephemeral_followup_error(interaction=interaction, message=format_party_error_message(error=err))
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception("Failed to process /party remove for %r in server %s", alias, ctx.guild_id)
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


async def handle_slash_party_move(
    *,
    interaction: discord.Interaction,
    user: discord.Member,
    from_party: str,
    to_party: str,
) -> None:
    """Moves a server member from `from_party` to `to_party` as a permanent member (leader/admin of destination)."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction)
    try:
        outcome = await move_member_between_parties(
            ctx=ctx,
            actor=interaction.user,
            from_party=PartyByAlias(from_party),
            to_party=PartyByAlias(to_party),
            target=user,
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except PartyError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_ephemeral_followup_error(interaction=interaction, message=format_party_error_message(error=err))
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception(
            "Failed to process /party move from %r to %r in server %s",
            from_party,
            to_party,
            ctx.guild_id,
        )
        await send_ephemeral_followup_error(interaction=interaction, message=GENERIC_ERROR)
        return

    embed = build_party_notice_embed(
        description=format_party_member_moved_message(outcome=outcome),
        embed_color=embed_color,
    )
    await interaction.followup.send(
        embed=embed,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def handle_slash_party_promote(
    *,
    interaction: discord.Interaction,
    alias: str,
    user: discord.Member,
) -> None:
    """Promotes a server member to party leader (leader/admin only)."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction)
    try:
        outcome = await promote_members_to_leaders(
            ctx=ctx,
            actor=interaction.user,
            party=PartyByAlias(alias),
            targets=(user,),
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except PartyError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_ephemeral_followup_error(interaction=interaction, message=format_party_error_message(error=err))
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception("Failed to process /party promote for %r in server %s", alias, ctx.guild_id)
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
    interaction: discord.Interaction,
    alias: str,
    user: discord.User,
) -> None:
    """Removes party leader status from a user (leader/admin only)."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction)
    try:
        outcome = await demote_leaders_from_party(
            ctx=ctx,
            actor=interaction.user,
            party=PartyByAlias(alias),
            targets=(user,),
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except PartyError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_ephemeral_followup_error(interaction=interaction, message=format_party_error_message(error=err))
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception("Failed to process /party demote for %r in server %s", alias, ctx.guild_id)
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


async def handle_slash_party_self(
    *,
    interaction: discord.Interaction,
    alias: str,
) -> None:
    """Sends an ephemeral `PartySelfView` card with the caller's membership details and edit button."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
    try:
        self_info = await get_party_self_info(
            ctx=ctx,
            actor=interaction.user,
            party=PartyByAlias(alias),
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except PartyError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await edit_ephemeral_deferred_error(
            interaction=interaction,
            message=format_party_error_message(error=err),
        )
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception("Failed to load /party self for %r in server %s", alias, ctx.guild_id)
        await edit_ephemeral_deferred_error(interaction=interaction, message=GENERIC_ERROR)
        return

    view_ctx = ViewContext.from_interaction(
        interaction=interaction,
        embed_color=embed_color,
    )
    view = PartySelfView(
        view_ctx=view_ctx,
        self_info=self_info,
        user=interaction.user,
        is_ephemeral=True,
        interaction=interaction,
    )
    await interaction.edit_original_response(view=view)


async def handle_slash_party_delete(
    *,
    interaction: discord.Interaction,
    alias: str,
) -> None:
    """Sends an ephemeral delete confirmation view and posts a public summary on confirmation."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
    try:
        delete_ctx = await prepare_party_delete(
            ctx=ctx,
            actor=interaction.user,
            party=PartyByAlias(alias),
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except PartyError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await edit_ephemeral_deferred_error(
            interaction=interaction,
            message=format_party_error_message(error=err),
        )
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception("Failed to prepare /party delete for %r in server %s", alias, ctx.guild_id)
        await edit_ephemeral_deferred_error(interaction=interaction, message=GENERIC_ERROR)
        return

    async def _on_confirmed(confirm_interaction: discord.Interaction, result: DeletePartyResult) -> None:
        embed = build_party_notice_embed(
            description=format_party_deleted_message(party=result.party, role_warnings=result.role_warnings),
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

    view_ctx = ViewContext.from_interaction(
        interaction=interaction,
        embed_color=embed_color,
    )
    view = PartyDeleteConfirmView(
        view_ctx=view_ctx,
        party=delete_ctx.party,
        is_ephemeral=True,
        interaction=interaction,
        on_confirmed=_on_confirmed,
    )
    await interaction.edit_original_response(view=view)


async def handle_slash_party_channel(
    *,
    interaction: discord.Interaction,
    alias: str,
) -> None:
    """Sends an ephemeral channel editor view to attach or clear a channel or thread for `<alias>`."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
    try:
        channel_ctx = await prepare_party_channel_edit(
            ctx=ctx,
            actor=interaction.user,
            party=PartyByAlias(alias),
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except PartyError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await edit_ephemeral_deferred_error(
            interaction=interaction,
            message=format_party_error_message(error=err),
        )
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception("Failed to prepare /party channel for %r in server %s", alias, ctx.guild_id)
        await edit_ephemeral_deferred_error(interaction=interaction, message=GENERIC_ERROR)
        return

    view_ctx = ViewContext.from_interaction(
        interaction=interaction,
        embed_color=embed_color,
    )
    view = PartyChannelEditView(
        view_ctx=view_ctx,
        party=channel_ctx.party,
        is_ephemeral=True,
        interaction=interaction,
    )
    await edit_original_view(interaction=interaction, view=view)
