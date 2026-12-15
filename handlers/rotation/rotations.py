import logging

import discord
from discord.ext import commands

from data.metrics.constants import MetricOutcome
from handlers.common import (
    mark_command_error_outcome,
    set_command_metric_outcome,
    validate_interaction_guild,
)
from handlers.rotation.common import (
    resolve_channel_rotation_ref,
    resolve_interaction_channel_id,
    resolve_optional_alias_rotation_ref,
    send_deferred_error,
    send_ephemeral_embed,
)
from services.availability.errors import AvailabilityError
from services.common import get_embed_color
from services.context import GuildContext
from services.errors import AdminPermissionError
from services.party.errors import PartyError
from services.rotation.availability import load_rotation_availability
from services.rotation.errors import RotationError
from services.rotation.rotations import (
    load_rotation_info_card,
    load_server_rotations_page,
    prepare_rotation_delete,
    prepare_rotation_edit,
    update_rotation_channel,
)
from services.rotation.types import CreateRotationResult
from services.rotation.validation import validate_rotation_create_precheck
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR
from utils.interactions import (
    edit_ephemeral_deferred_error,
    edit_original_view,
    ensure_interaction_deferred,
    send_ephemeral_notice,
    send_followup_view,
)
from views.availability.formatting import format_availability_error_message
from views.common import ViewContext
from views.party.availability_view import PartyAvailabilityView
from views.party.formatting import format_party_error_message
from views.rotation.delete_view import RotationDeleteConfirmView
from views.rotation.formatting.common import ROTATION_PAGE_SIZE
from views.rotation.formatting.errors import (
    format_rotation_error_message,
    format_rotation_role_warnings,
)
from views.rotation.formatting.notices import format_rotation_channel_updated_message
from views.rotation.info_view import RotationInfoView
from views.rotation.launcher_view import RotationEditLauncherView
from views.rotation.list_view import RotationListView
from views.rotation.modals import CreateRotationModal

logger = logging.getLogger(__name__)


async def handle_slash_rotation_create(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
) -> None:
    """Runs zero-DB pre-modal admin/channel checks, opens `CreateRotationModal`, and posts `RotationInfoView`."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    # Step 1: Validate admin permission, channel type/permissions, and cached channel binding before opening the modal.
    try:
        validate_rotation_create_precheck(
            guild_id=interaction.guild.id,
            actor=interaction.user,
            channel=interaction.channel,
            guild=interaction.guild,
        )
    except AdminPermissionError:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_ephemeral_notice(interaction=interaction, message=ADMIN_PERMISSION_ERROR)
        return
    except RotationError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_ephemeral_notice(interaction=interaction, message=format_rotation_error_message(error=err))
        return

    # Step 2: Post the live RotationInfoView publicly once the modal submits and commits.
    async def _on_created(submit_interaction: discord.Interaction, result: CreateRotationResult) -> None:
        embed_color = await get_embed_color(guild_id=submit_interaction.guild.id)
        view_ctx = ViewContext.from_interaction(
            interaction=submit_interaction,
            embed_color=embed_color,
            bot=bot,
        )
        info_view = await RotationInfoView.from_rotation(
            view_ctx=view_ctx,
            rotation=result.rotation,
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
                logger.debug("Could not capture original response for created rotation %s", result.rotation.party.alias)

        warning_text = format_rotation_role_warnings(warnings=result.role_warnings)
        if warning_text is not None:
            await send_ephemeral_notice(interaction=submit_interaction, message=warning_text)

    # Step 3: Open the modal immediately without deferring.
    modal = CreateRotationModal(
        channel=interaction.channel,
        author_id=interaction.user.id,
        on_success=_on_created,
        response_mode="public_message",
    )
    await interaction.response.send_modal(modal)


async def handle_slash_rotation_list(*, interaction: discord.Interaction) -> None:
    """Displays an ephemeral paginated list of all rotations in the server sorted by alias."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
    try:
        data = await load_server_rotations_page(
            ctx=ctx,
            page=0,
            page_size=ROTATION_PAGE_SIZE,
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except RotationError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await edit_ephemeral_deferred_error(
            interaction=interaction,
            message=format_rotation_error_message(error=err),
        )
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception("Failed to load /rotation list in server %s", ctx.guild_id)
        await edit_ephemeral_deferred_error(interaction=interaction, message=GENERIC_ERROR)
        return

    view_ctx = ViewContext.from_interaction(interaction=interaction, embed_color=embed_color)
    view = RotationListView(
        view_ctx=view_ctx,
        list_page=data.page,
        is_ephemeral=True,
        interaction=interaction,
    )
    await edit_original_view(interaction=interaction, view=view)


async def handle_slash_rotation_view(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    alias: str | None = None,
    public: bool = False,
) -> None:
    """Displays `RotationInfoView` ephemerally by default or publicly when `public=True`."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    is_ephemeral = not public
    ctx = GuildContext.from_interaction(interaction=interaction, bot=bot)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=is_ephemeral)
    try:
        rotation_ref = resolve_optional_alias_rotation_ref(
            interaction=interaction,
            alias=alias,
            action="view",
        )
        data = await load_rotation_info_card(
            ctx=ctx,
            rotation=rotation_ref,
            viewer_id=interaction.user.id,
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except RotationError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_deferred_error(
            interaction=interaction,
            message=format_rotation_error_message(error=err),
            is_ephemeral=is_ephemeral,
        )
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception("Failed to load /rotation view (%r) in server %s", alias, ctx.guild_id)
        await send_deferred_error(
            interaction=interaction,
            message=GENERIC_ERROR,
            is_ephemeral=is_ephemeral,
        )
        return

    view_ctx = ViewContext.from_interaction(
        interaction=interaction,
        embed_color=embed_color,
        bot=bot,
    )
    view = RotationInfoView(
        view_ctx=view_ctx,
        summary=data.summary,
        display_names=data.display_names,
        is_ephemeral=is_ephemeral,
        interaction=interaction if is_ephemeral else None,
    )
    if is_ephemeral:
        await edit_original_view(interaction=interaction, view=view)
        return
    view.message = await send_followup_view(interaction=interaction, view=view)


async def handle_slash_rotation_availability(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    when: str | None = None,
    public: bool = False,
) -> None:
    """Lists active roster members of the bound channel's rotation available at `when` (defaulting to now)."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    is_ephemeral = not public
    ctx = GuildContext.from_interaction(interaction=interaction, bot=bot)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=is_ephemeral)
    try:
        channel_id = resolve_interaction_channel_id(interaction=interaction)
        if channel_id is None:
            raise RotationError.channel_not_bound(channel_id=None, action="availability")
        result = await load_rotation_availability(
            ctx=ctx,
            requester=interaction.user,
            channel_id=channel_id,
            raw_when=when,
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except RotationError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_deferred_error(
            interaction=interaction,
            message=format_rotation_error_message(error=err),
            is_ephemeral=is_ephemeral,
        )
        return
    except PartyError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_deferred_error(
            interaction=interaction,
            message=format_party_error_message(error=err),
            is_ephemeral=is_ephemeral,
        )
        return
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
        logger.exception("Failed to load /rotation availability in server %s", ctx.guild_id)
        await send_deferred_error(
            interaction=interaction,
            message=GENERIC_ERROR,
            is_ephemeral=is_ephemeral,
        )
        return

    view_ctx = ViewContext.from_interaction(
        interaction=interaction,
        embed_color=embed_color,
        bot=bot,
    )
    view = PartyAvailabilityView(
        view_ctx=view_ctx,
        result=result,
        entity_label="rotation",
        is_ephemeral=is_ephemeral,
        interaction=interaction if is_ephemeral else None,
    )
    if is_ephemeral:
        await edit_original_view(interaction=interaction, view=view)
    else:
        view.message = await send_followup_view(interaction=interaction, view=view)

    warning_text = format_rotation_role_warnings(warnings=result.role_warnings)
    if warning_text is not None:
        await send_ephemeral_notice(interaction=interaction, message=warning_text)


async def handle_slash_rotation_edit(*, interaction: discord.Interaction) -> None:
    """Sends an ephemeral launcher card opening the pre-filled `EditRotationModal`."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
    try:
        rotation_ref = resolve_channel_rotation_ref(interaction=interaction, action="edit")
        edit_ctx = await prepare_rotation_edit(
            ctx=ctx,
            actor=interaction.user,
            rotation=rotation_ref,
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except RotationError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await edit_ephemeral_deferred_error(
            interaction=interaction,
            message=format_rotation_error_message(error=err),
        )
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception("Failed to prepare /rotation edit in server %s", ctx.guild_id)
        await edit_ephemeral_deferred_error(interaction=interaction, message=GENERIC_ERROR)
        return

    view_ctx = ViewContext.from_interaction(interaction=interaction, embed_color=embed_color)
    view = RotationEditLauncherView(
        view_ctx=view_ctx,
        rotation=edit_ctx.rotation,
        is_ephemeral=True,
        interaction=interaction,
    )
    await edit_original_view(interaction=interaction, view=view)


async def handle_slash_rotation_channel(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    channel: object,
    alias: str | None = None,
) -> None:
    """Moves a rotation's bound Discord channel or thread (Server Admin only)."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    # Pass bot so archived threads missing from guild cache can still be fetched via REST.
    ctx = GuildContext.from_interaction(interaction=interaction, bot=bot)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
    try:
        rotation_ref = resolve_optional_alias_rotation_ref(
            interaction=interaction,
            alias=alias,
            action="channel",
        )
        result = await update_rotation_channel(
            ctx=ctx,
            actor=interaction.user,
            rotation=rotation_ref,
            channel=channel,
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except AdminPermissionError:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await edit_ephemeral_deferred_error(interaction=interaction, message=ADMIN_PERMISSION_ERROR)
        return
    except RotationError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await edit_ephemeral_deferred_error(
            interaction=interaction,
            message=format_rotation_error_message(error=err),
        )
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception("Failed to move /rotation channel (%r) in server %s", alias, ctx.guild_id)
        await edit_ephemeral_deferred_error(interaction=interaction, message=GENERIC_ERROR)
        return

    await send_ephemeral_embed(
        interaction=interaction,
        description=format_rotation_channel_updated_message(result=result),
        embed_color=embed_color,
    )


async def handle_slash_rotation_delete(
    *,
    interaction: discord.Interaction,
    alias: str | None = None,
) -> None:
    """Prompts ephemerally to confirm deleting a rotation (Server Admin only)."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
    try:
        rotation_ref = resolve_optional_alias_rotation_ref(
            interaction=interaction,
            alias=alias,
            action="delete",
        )
        delete_ctx = await prepare_rotation_delete(
            ctx=ctx,
            actor=interaction.user,
            rotation=rotation_ref,
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except AdminPermissionError:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await edit_ephemeral_deferred_error(interaction=interaction, message=ADMIN_PERMISSION_ERROR)
        return
    except RotationError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await edit_ephemeral_deferred_error(
            interaction=interaction,
            message=format_rotation_error_message(error=err),
        )
        return
    except Exception as err:
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception("Failed to prepare /rotation delete (%r) in server %s", alias, ctx.guild_id)
        await edit_ephemeral_deferred_error(interaction=interaction, message=GENERIC_ERROR)
        return

    view_ctx = ViewContext.from_interaction(interaction=interaction, embed_color=embed_color)
    view = RotationDeleteConfirmView(
        view_ctx=view_ctx,
        rotation=delete_ctx.rotation,
        is_ephemeral=True,
        interaction=interaction,
    )
    await edit_original_view(interaction=interaction, view=view)
