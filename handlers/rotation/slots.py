import logging

import discord

from handlers.rotation.common import execute_ephemeral_rotation_command, send_ephemeral_embed
from services.rotation.slots import (
    add_rotation_slot,
    load_slot_priority_editor,
    prepare_slot_delete,
    rename_rotation_slot,
)
from utils.interactions import edit_original_view
from views.common import ViewContext
from views.rotation.delete_view import SlotDeleteConfirmView
from views.rotation.formatting.notices import (
    format_rotation_slot_added_message,
    format_rotation_slot_renamed_message,
)
from views.rotation.priority_view import SlotPriorityEditorView

logger = logging.getLogger(__name__)


async def handle_slash_rotation_slot_add(
    *,
    interaction: discord.Interaction,
    name: str,
    team: str | None = None,
) -> None:
    """Adds a named map slot to a team in the bound channel's rotation (Leader/Admin only)."""
    executed = await execute_ephemeral_rotation_command(
        interaction=interaction,
        action="slot_add",
        command_label="/rotation slot add",
        log=logger,
        operation=lambda ctx, rotation_ref: add_rotation_slot(
            ctx=ctx,
            actor=interaction.user,
            rotation=rotation_ref,
            name=name,
            team=team,
        ),
    )
    if executed is None:
        return

    _ctx, outcome, embed_color = executed
    await send_ephemeral_embed(
        interaction=interaction,
        description=format_rotation_slot_added_message(outcome=outcome),
        embed_color=embed_color,
    )


async def handle_slash_rotation_slot_rename(
    *,
    interaction: discord.Interaction,
    slot: str,
    name: str,
    team: str | None = None,
) -> None:
    """Renames an existing map slot in the bound channel's rotation (Leader/Admin only)."""
    executed = await execute_ephemeral_rotation_command(
        interaction=interaction,
        action="slot_rename",
        command_label="/rotation slot rename",
        log=logger,
        operation=lambda ctx, rotation_ref: rename_rotation_slot(
            ctx=ctx,
            actor=interaction.user,
            rotation=rotation_ref,
            slot=slot,
            new_name=name,
            team=team,
        ),
    )
    if executed is None:
        return

    _ctx, outcome, embed_color = executed
    await send_ephemeral_embed(
        interaction=interaction,
        description=format_rotation_slot_renamed_message(outcome=outcome),
        embed_color=embed_color,
    )


async def handle_slash_rotation_slot_remove(
    *,
    interaction: discord.Interaction,
    slot: str,
    team: str | None = None,
) -> None:
    """Validates slot removal guards and shows an ephemeral delete confirmation card (Leader/Admin only)."""
    executed = await execute_ephemeral_rotation_command(
        interaction=interaction,
        action="slot_delete",
        command_label="/rotation slot remove",
        log=logger,
        operation=lambda ctx, rotation_ref: prepare_slot_delete(
            ctx=ctx,
            actor=interaction.user,
            rotation=rotation_ref,
            slot=slot,
            team=team,
        ),
    )
    if executed is None:
        return

    _ctx, delete_ctx, embed_color = executed
    # Pass interaction and is_ephemeral=True so timeout handling can disable buttons on the deferred ephemeral card.
    view_ctx = ViewContext.from_interaction(interaction=interaction, embed_color=embed_color)
    view = SlotDeleteConfirmView(
        view_ctx=view_ctx,
        rotation=delete_ctx.rotation,
        team=delete_ctx.team,
        slot=delete_ctx.slot,
        priority_count=delete_ctx.priority_count,
        is_ephemeral=True,
        interaction=interaction,
    )
    await edit_original_view(interaction=interaction, view=view)


async def handle_slash_rotation_slot_priority(
    *,
    interaction: discord.Interaction,
    slot: str,
    team: str | None = None,
) -> None:
    """Loads a slot's priority pool and opens the interactive ephemeral `SlotPriorityEditorView`."""
    executed = await execute_ephemeral_rotation_command(
        interaction=interaction,
        action="slot_priority",
        command_label="/rotation slot priority",
        log=logger,
        operation=lambda ctx, rotation_ref: load_slot_priority_editor(
            ctx=ctx,
            actor=interaction.user,
            rotation=rotation_ref,
            slot=slot,
            team=team,
        ),
    )
    if executed is None:
        return

    _ctx, editor_data, embed_color = executed
    # Mount the interactive UserSelect editor on the deferred ephemeral interaction so only the caller controls it.
    view_ctx = ViewContext.from_interaction(interaction=interaction, embed_color=embed_color)
    view = SlotPriorityEditorView.from_editor_data(
        view_ctx=view_ctx,
        data=editor_data,
        is_ephemeral=True,
        interaction=interaction,
    )
    await edit_original_view(interaction=interaction, view=view)
