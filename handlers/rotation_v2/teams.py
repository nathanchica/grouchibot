"""Slash command handlers for rotation v2 team management."""

import logging

import discord
from discord.ext import commands

from data.rotation_v2.protocols import RotationUnitOfWorkFactory
from services.rotation_v2.teams import (
    DeleteTeamResult,
    add_team,
    prepare_team_delete,
    rename_team,
)
from utils.interactions import edit_original_view
from views.context import ViewContext
from views.rotation_v2.delete_view import TeamDeleteConfirmView
from views.rotation_v2.formatting.notices import (
    format_rotation_team_added_message,
    format_rotation_team_renamed_message,
)

from .common import (
    execute_ephemeral_rotation_command,
    resolve_runtime_and_dispatcher,
    send_ephemeral_embed,
)
from .runtime import RotationV2Runtime

logger = logging.getLogger(__name__)


async def handle_slash_rotation_team_add(
    *,
    interaction: discord.Interaction,
    name: str,
    runtime: RotationV2Runtime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Adds a named team to the bound channel's rotation (Leader/Admin only)."""
    _resolved_runtime, dispatcher = resolve_runtime_and_dispatcher(runtime=runtime)
    executed = await execute_ephemeral_rotation_command(
        interaction=interaction,
        action="team_add",
        command_label="/rotation team add",
        log=logger,
        operation=lambda guild_id, actor, rotation_ref: add_team(
            server_id=guild_id,
            actor=actor,
            rotation=rotation_ref,
            name=name,
            dispatcher=dispatcher,
            uow_factory=uow_factory,
        ),
    )
    if executed is None:
        return

    _guild_id, _actor, result, embed_color = executed
    await send_ephemeral_embed(
        interaction=interaction,
        description=format_rotation_team_added_message(result=result),
        embed_color=embed_color,
    )


async def handle_slash_rotation_team_rename(
    *,
    interaction: discord.Interaction,
    team: str,
    name: str,
    runtime: RotationV2Runtime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Renames an existing team in the bound channel's rotation (Leader/Admin only)."""
    _resolved_runtime, dispatcher = resolve_runtime_and_dispatcher(runtime=runtime)
    executed = await execute_ephemeral_rotation_command(
        interaction=interaction,
        action="team_rename",
        command_label="/rotation team rename",
        log=logger,
        operation=lambda guild_id, actor, rotation_ref: rename_team(
            server_id=guild_id,
            actor=actor,
            rotation=rotation_ref,
            team=team,
            new_name=name,
            dispatcher=dispatcher,
            uow_factory=uow_factory,
        ),
    )
    if executed is None:
        return

    _guild_id, _actor, result, embed_color = executed
    await send_ephemeral_embed(
        interaction=interaction,
        description=format_rotation_team_renamed_message(result=result),
        embed_color=embed_color,
    )


async def handle_slash_rotation_team_remove(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    team: str,
    runtime: RotationV2Runtime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Validates team removal guards and shows an ephemeral delete confirmation card (Leader/Admin only)."""
    del bot
    resolved_runtime, dispatcher = resolve_runtime_and_dispatcher(runtime=runtime)
    executed = await execute_ephemeral_rotation_command(
        interaction=interaction,
        action="team_delete",
        command_label="/rotation team remove",
        log=logger,
        operation=lambda guild_id, actor, rotation_ref: prepare_team_delete(
            server_id=guild_id,
            actor=actor,
            rotation=rotation_ref,
            team=team,
            uow_factory=uow_factory,
        ),
    )
    if executed is None:
        return

    _guild_id, _actor, delete_ctx, embed_color = executed

    async def _on_deleted(confirm_interaction: discord.Interaction, result: DeleteTeamResult) -> None:
        del confirm_interaction
        if resolved_runtime is not None:
            await resolved_runtime.delivery.delete_channel_messages(
                server_id=result.rotation.server_id,
                channel_id=result.rotation.channel_id,
                message_ids=(*result.deleted_fill_message_ids, *result.deleted_checkin_message_ids),
            )

    view_ctx = ViewContext.from_interaction(interaction=interaction, embed_color=embed_color)
    view = TeamDeleteConfirmView(
        view_ctx=view_ctx,
        context=delete_ctx,
        is_ephemeral=True,
        interaction=interaction,
        on_confirmed=_on_deleted,
        dispatcher=dispatcher,
    )
    await edit_original_view(interaction=interaction, view=view)
