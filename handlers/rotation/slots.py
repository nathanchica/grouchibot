"""Slash command handlers for rotation slot management and lead slot overrides."""

import logging

import discord
from discord.ext import commands

from handlers.rotation.common import (
    execute_bound_rotation_command,
    execute_ephemeral_rotation_command,
    publish_public_rotation_view,
    send_deferred_ephemeral_embed,
    send_ephemeral_embed,
)
from services.rotation.overrides import (
    assign_rotation_slot,
    swap_rotation_slots,
    unassign_rotation_slot,
)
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
from views.rotation.formatting.overrides import (
    format_rotation_slot_seed_cleared_message,
    format_rotation_slot_seeded_message,
)
from views.rotation.override_views import (
    build_rotation_slot_assigned_view,
    build_rotation_slot_unassigned_view,
    build_rotation_slots_swapped_view,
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


async def handle_slash_rotation_slot_assign(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    slot: str,
    user: discord.Member,
    duration: str | None = None,
    when: str | None = None,
    team: str | None = None,
) -> None:
    """Pre-seeds a stopped slot ephemerally or manually assigns a running slot publicly (Leader/Admin only)."""
    # Phase 1: Validate guild scope, run the assign service, and load the guild embed color.
    executed = await execute_bound_rotation_command(
        bot=bot,
        interaction=interaction,
        action="slot_assign",
        command_label="/rotation slot assign",
        log=logger,
        default_ephemeral=True,
        operation=lambda ctx, rotation_ref: assign_rotation_slot(
            ctx=ctx,
            actor=interaction.user,
            rotation=rotation_ref,
            slot=slot,
            target=user,
            raw_duration=duration,
            raw_when=when,
            team=team,
        ),
    )
    if executed is None:
        return

    _ctx, outcome, embed_color, is_ephemeral = executed
    # Phase 2: Stopped rotations always reply ephemerally (even if deferred publicly before a stop race);
    # running rotations post the public assignment card with conditional target mentions.
    if outcome.mode == "seeded":
        await send_deferred_ephemeral_embed(
            interaction=interaction,
            description=format_rotation_slot_seeded_message(outcome=outcome),
            embed_color=embed_color,
            is_ephemeral=is_ephemeral,
            log=logger,
        )
        return

    view, allowed_mentions = build_rotation_slot_assigned_view(outcome=outcome, embed_color=embed_color)
    await publish_public_rotation_view(
        interaction=interaction,
        view=view,
        is_ephemeral=is_ephemeral,
        ephemeral_confirmation="Slot assigned.",
        allowed_mentions=allowed_mentions,
        log=logger,
    )


async def handle_slash_rotation_slot_unassign(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    slot: str,
    when: str | None = None,
    team: str | None = None,
) -> None:
    """Clears a stopped slot seed ephemerally or vacates a running slot shift chain publicly (Leader/Admin only)."""
    # Phase 1: Validate guild scope, run the unassign service, and load the guild embed color.
    executed = await execute_bound_rotation_command(
        bot=bot,
        interaction=interaction,
        action="slot_unassign",
        command_label="/rotation slot unassign",
        log=logger,
        default_ephemeral=True,
        operation=lambda ctx, rotation_ref: unassign_rotation_slot(
            ctx=ctx,
            actor=interaction.user,
            rotation=rotation_ref,
            slot=slot,
            raw_when=when,
            team=team,
        ),
    )
    if executed is None:
        return

    _ctx, outcome, embed_color, is_ephemeral = executed
    # Phase 2: Stopped rotations always reply ephemerally (even after a defer race);
    # running rotations post a non-pinging public unassign card.
    if outcome.mode == "seed_cleared":
        await send_deferred_ephemeral_embed(
            interaction=interaction,
            description=format_rotation_slot_seed_cleared_message(outcome=outcome),
            embed_color=embed_color,
            is_ephemeral=is_ephemeral,
            log=logger,
        )
        return

    view = build_rotation_slot_unassigned_view(outcome=outcome, embed_color=embed_color)
    await publish_public_rotation_view(
        interaction=interaction,
        view=view,
        is_ephemeral=is_ephemeral,
        ephemeral_confirmation="Slot unassigned.",
        log=logger,
    )


async def handle_slash_rotation_slot_swap(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    slot_a: str,
    slot_b: str,
) -> None:
    """Immediately swaps active holders between two slots in a running rotation (Leader/Admin only)."""
    # Phase 1: Validate guild scope, run the swap service, and load the guild embed color.
    executed = await execute_bound_rotation_command(
        bot=bot,
        interaction=interaction,
        action="slot_swap",
        command_label="/rotation slot swap",
        log=logger,
        default_ephemeral=False,
        operation=lambda ctx, rotation_ref: swap_rotation_slots(
            ctx=ctx,
            actor=interaction.user,
            rotation=rotation_ref,
            slot_a=slot_a,
            slot_b=slot_b,
        ),
    )
    if executed is None:
        return

    _ctx, outcome, embed_color, is_ephemeral = executed
    # Phase 2: Distinguish a two-way swap from a single-holder move into OPEN for the ephemeral placeholder,
    # then publish the public swap card pinging only actively moved holders.
    view, allowed_mentions = build_rotation_slots_swapped_view(outcome=outcome, embed_color=embed_color)
    ephemeral_confirmation = (
        "Slots swapped."
        if outcome.moved_from_a_user_id is not None and outcome.moved_from_b_user_id is not None
        else "Slot moved."
    )
    await publish_public_rotation_view(
        interaction=interaction,
        view=view,
        is_ephemeral=is_ephemeral,
        ephemeral_confirmation=ephemeral_confirmation,
        allowed_mentions=allowed_mentions,
        log=logger,
    )
