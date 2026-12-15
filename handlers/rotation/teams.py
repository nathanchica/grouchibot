import logging

import discord

from handlers.rotation.common import execute_ephemeral_rotation_command, send_ephemeral_embed
from services.rotation.teams import (
    add_rotation_team,
    prepare_team_delete,
    rename_rotation_team,
)
from utils.interactions import edit_original_view
from views.common import ViewContext
from views.rotation.delete_view import TeamDeleteConfirmView
from views.rotation.formatting.notices import (
    format_rotation_team_added_message,
    format_rotation_team_renamed_message,
)

logger = logging.getLogger(__name__)


async def handle_slash_rotation_team_add(
    *,
    interaction: discord.Interaction,
    name: str,
) -> None:
    """Adds a named team to the bound channel's rotation (Leader/Admin only)."""
    executed = await execute_ephemeral_rotation_command(
        interaction=interaction,
        action="team_add",
        command_label="/rotation team add",
        log=logger,
        operation=lambda ctx, rotation_ref: add_rotation_team(
            ctx=ctx,
            actor=interaction.user,
            rotation=rotation_ref,
            name=name,
        ),
    )
    if executed is None:
        return

    _ctx, outcome, embed_color = executed
    await send_ephemeral_embed(
        interaction=interaction,
        description=format_rotation_team_added_message(outcome=outcome),
        embed_color=embed_color,
    )


async def handle_slash_rotation_team_rename(
    *,
    interaction: discord.Interaction,
    team: str,
    name: str,
) -> None:
    """Renames an existing team in the bound channel's rotation (Leader/Admin only)."""
    executed = await execute_ephemeral_rotation_command(
        interaction=interaction,
        action="team_rename",
        command_label="/rotation team rename",
        log=logger,
        operation=lambda ctx, rotation_ref: rename_rotation_team(
            ctx=ctx,
            actor=interaction.user,
            rotation=rotation_ref,
            team=team,
            new_name=name,
        ),
    )
    if executed is None:
        return

    _ctx, outcome, embed_color = executed
    await send_ephemeral_embed(
        interaction=interaction,
        description=format_rotation_team_renamed_message(outcome=outcome),
        embed_color=embed_color,
    )


async def handle_slash_rotation_team_remove(
    *,
    interaction: discord.Interaction,
    team: str,
) -> None:
    """Validates team removal guards and shows an ephemeral delete confirmation card (Leader/Admin only)."""
    executed = await execute_ephemeral_rotation_command(
        interaction=interaction,
        action="team_delete",
        command_label="/rotation team remove",
        log=logger,
        operation=lambda ctx, rotation_ref: prepare_team_delete(
            ctx=ctx,
            actor=interaction.user,
            rotation=rotation_ref,
            team=team,
        ),
    )
    if executed is None:
        return

    _ctx, delete_ctx, embed_color = executed
    # Pass interaction and is_ephemeral=True so the view can disable its buttons cleanly if confirmation times out.
    view_ctx = ViewContext.from_interaction(interaction=interaction, embed_color=embed_color)
    view = TeamDeleteConfirmView(
        view_ctx=view_ctx,
        rotation=delete_ctx.rotation,
        team=delete_ctx.team,
        slot_count=delete_ctx.slot_count,
        is_ephemeral=True,
        interaction=interaction,
    )
    await edit_original_view(interaction=interaction, view=view)
