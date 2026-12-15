import logging

import discord

from data.metrics.constants import MetricOutcome
from handlers.common import (
    mark_command_error_outcome,
    set_command_metric_outcome,
    validate_interaction_guild,
)
from handlers.rotation.common import (
    resolve_channel_rotation_ref,
    resolve_interaction_channel_id,
    send_ephemeral_embed,
)
from services.common import get_embed_color
from services.context import GuildContext
from services.rotation.errors import RotationError
from services.rotation.leaders import demote_rotation_leaders, promote_rotation_leaders
from services.rotation.members import (
    add_members_to_rotation,
    join_server_rotation,
    leave_server_rotation,
    remove_member_from_rotation,
)
from services.rotation.types import AddRotationMembersOutcome, RotationRef
from services.rotation.validation import validate_rotation_bound_channel_precheck
from utils.constants import GENERIC_ERROR
from utils.interactions import (
    edit_ephemeral_deferred_error,
    ensure_interaction_deferred,
    send_ephemeral_notice,
)
from views.rotation.formatting.errors import format_rotation_error_message
from views.rotation.formatting.notices import (
    format_rotation_joined_message,
    format_rotation_leaders_demoted_message,
    format_rotation_leaders_promoted_message,
    format_rotation_left_message,
    format_rotation_member_removed_message,
    format_rotation_members_added_message,
)
from views.rotation.modals import AddRotationMembersModal

logger = logging.getLogger(__name__)


async def handle_slash_rotation_join(*, interaction: discord.Interaction) -> None:
    """Joins the bound channel's rotation roster after validating all 3 prerequisites."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
    try:
        rotation_ref = resolve_channel_rotation_ref(interaction=interaction, action="join")
        result = await join_server_rotation(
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
        logger.exception("Failed to process /rotation join in server %s", ctx.guild_id)
        await edit_ephemeral_deferred_error(interaction=interaction, message=GENERIC_ERROR)
        return

    await send_ephemeral_embed(
        interaction=interaction,
        description=format_rotation_joined_message(result=result),
        embed_color=embed_color,
    )


async def handle_slash_rotation_leave(*, interaction: discord.Interaction) -> None:
    """Removes the caller from the bound channel's rotation roster and cleans up priorities/seeds/shifts."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
    try:
        rotation_ref = resolve_channel_rotation_ref(interaction=interaction, action="leave")
        result = await leave_server_rotation(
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
        logger.exception("Failed to process /rotation leave in server %s", ctx.guild_id)
        await edit_ephemeral_deferred_error(interaction=interaction, message=GENERIC_ERROR)
        return

    await send_ephemeral_embed(
        interaction=interaction,
        description=format_rotation_left_message(result=result),
        embed_color=embed_color,
    )


async def handle_slash_rotation_promote(
    *,
    interaction: discord.Interaction,
    user: discord.Member,
) -> None:
    """Promotes a guild member to rotation leader in the bound channel (Leader/Admin only)."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
    try:
        rotation_ref = resolve_channel_rotation_ref(interaction=interaction, action="promote")
        outcome = await promote_rotation_leaders(
            ctx=ctx,
            actor=interaction.user,
            rotation=rotation_ref,
            targets=(user,),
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
        logger.exception("Failed to process /rotation promote in server %s", ctx.guild_id)
        await edit_ephemeral_deferred_error(interaction=interaction, message=GENERIC_ERROR)
        return

    await send_ephemeral_embed(
        interaction=interaction,
        description=format_rotation_leaders_promoted_message(outcome=outcome),
        embed_color=embed_color,
    )


async def handle_slash_rotation_demote(
    *,
    interaction: discord.Interaction,
    user: discord.User,
) -> None:
    """Removes rotation leader status from a user in the bound channel (Leader/Admin only)."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
    try:
        rotation_ref = resolve_channel_rotation_ref(interaction=interaction, action="demote")
        outcome = await demote_rotation_leaders(
            ctx=ctx,
            actor=interaction.user,
            rotation=rotation_ref,
            targets=(user,),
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
        logger.exception("Failed to process /rotation demote in server %s", ctx.guild_id)
        await edit_ephemeral_deferred_error(interaction=interaction, message=GENERIC_ERROR)
        return

    await send_ephemeral_embed(
        interaction=interaction,
        description=format_rotation_leaders_demoted_message(outcome=outcome),
        embed_color=embed_color,
    )


async def handle_slash_rotation_member_add(
    *,
    interaction: discord.Interaction,
    user: discord.Member | None = None,
) -> None:
    """Opens `AddRotationMembersModal` when `user` is omitted, or immediately adds `user` ephemerally."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    # Step 1: When no user is supplied, run a zero-DB cache check and open the multi-user modal.
    if user is None:
        channel_id = resolve_interaction_channel_id(interaction=interaction)
        try:
            binding = validate_rotation_bound_channel_precheck(
                guild_id=interaction.guild.id,
                channel_id=channel_id,
                action="member_add",
            )
        except RotationError as err:
            set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_rotation_error_message(error=err),
            )
            return

        # Use the cached party_id and alias when warm; fall back to channel_id if cache is cold.
        if binding is not None:
            rotation_ref = RotationRef.by_id(binding.party_id)
            rotation_alias = binding.alias
        else:
            assert channel_id is not None
            rotation_ref = RotationRef.by_channel(channel_id)
            rotation_alias = None

        async def _on_added(submit_interaction: discord.Interaction, outcome: AddRotationMembersOutcome) -> None:
            embed_color = await get_embed_color(guild_id=submit_interaction.guild.id)
            await send_ephemeral_embed(
                interaction=submit_interaction,
                description=format_rotation_members_added_message(outcome=outcome),
                embed_color=embed_color,
            )

        modal = AddRotationMembersModal(
            rotation=rotation_ref,
            rotation_alias=rotation_alias,
            author_id=interaction.user.id,
            on_success=_on_added,
            response_mode="ephemeral_notice",
        )
        await interaction.response.send_modal(modal)
        return

    # Step 2: When a single user is supplied inline, defer ephemerally and add them directly.
    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
    try:
        rotation_ref = resolve_channel_rotation_ref(interaction=interaction, action="member_add")
        outcome = await add_members_to_rotation(
            ctx=ctx,
            actor=interaction.user,
            rotation=rotation_ref,
            targets=(user,),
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
        logger.exception("Failed to process /rotation member add in server %s", ctx.guild_id)
        await edit_ephemeral_deferred_error(interaction=interaction, message=GENERIC_ERROR)
        return

    await send_ephemeral_embed(
        interaction=interaction,
        description=format_rotation_members_added_message(outcome=outcome),
        embed_color=embed_color,
    )


async def handle_slash_rotation_member_remove(
    *,
    interaction: discord.Interaction,
    user: discord.User,
) -> None:
    """Removes a member (or departed user) from the bound channel's rotation roster (Leader/Admin only)."""
    if not await validate_interaction_guild(interaction=interaction):
        return

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
    try:
        rotation_ref = resolve_channel_rotation_ref(interaction=interaction, action="member_remove")
        outcome = await remove_member_from_rotation(
            ctx=ctx,
            actor=interaction.user,
            rotation=rotation_ref,
            target=user,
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
        logger.exception("Failed to process /rotation member remove in server %s", ctx.guild_id)
        await edit_ephemeral_deferred_error(interaction=interaction, message=GENERIC_ERROR)
        return

    await send_ephemeral_embed(
        interaction=interaction,
        description=format_rotation_member_removed_message(outcome=outcome),
        embed_color=embed_color,
    )
