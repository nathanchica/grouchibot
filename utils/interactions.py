import logging
from collections.abc import Sequence
from enum import StrEnum

import discord
from discord.ext import commands

logger = logging.getLogger(__name__)


class DeferredNoticeMode(StrEnum):
    """How an interaction was deferred, determining how private notices and errors must respond."""

    NONE = "none"
    MESSAGE_UPDATE = "message_update"
    PUBLIC_THINKING = "public_thinking"
    EPHEMERAL_THINKING = "ephemeral_thinking"


async def send_non_pinging_reply(
    *,
    context: commands.Context,
    message: str | None = None,
    embed: discord.Embed | None = None,
    view: discord.ui.View | discord.ui.LayoutView | None = None,
    file: discord.File | None = None,
    files: Sequence[discord.File] | None = None,
    delete_after: float | None = None,
) -> discord.Message | None:
    """Replies without pinging the caller or expanding user-supplied mentions, ignoring HTTP errors."""
    if file is not None and files is not None:
        raise ValueError("Cannot pass both file and files to send_non_pinging_reply.")

    kwargs: dict[str, object] = {
        "mention_author": False,
        "allowed_mentions": discord.AllowedMentions.none(),
    }
    if embed is not None:
        kwargs["embed"] = embed
    if view is not None:
        kwargs["view"] = view
    if file is not None:
        kwargs["file"] = file
    if files is not None:
        kwargs["files"] = files
    if delete_after is not None:
        kwargs["delete_after"] = delete_after

    try:
        if message is not None:
            return await context.reply(message, **kwargs)
        return await context.reply(**kwargs)
    except discord.HTTPException:
        logger.warning(
            "Failed to send reply in channel %s",
            getattr(context.channel, "id", None),
            exc_info=True,
        )
        return None


def _resolve_interaction_guild_id(*, interaction: discord.Interaction) -> int | None:
    guild = getattr(interaction, "guild", None)
    return getattr(guild, "id", None) or getattr(interaction, "guild_id", None)


async def send_ephemeral_notice(*, interaction: discord.Interaction, message: str) -> None:
    """Sends an ephemeral interaction notice via initial response or followup, ignoring Discord HTTP errors."""
    try:
        if interaction.response.is_done() is True:
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        logger.warning(
            "Failed to send ephemeral notice in server %s",
            _resolve_interaction_guild_id(interaction=interaction),
            exc_info=True,
        )


async def send_ephemeral_followup_error(*, interaction: discord.Interaction, message: str) -> None:
    """Deletes the deferred public thinking placeholder and sends an ephemeral error followup."""
    try:
        await interaction.delete_original_response()
    except discord.NotFound:
        pass
    except discord.HTTPException as err:
        logger.warning(
            "Failed to delete deferred response (status=%s); skipping followup to keep error private",
            err.status,
        )
        return
    await interaction.followup.send(message, ephemeral=True)


async def send_ephemeral_followup_notice(*, interaction: discord.Interaction, message: str) -> None:
    """Deletes a deferred public thinking placeholder and sends an ephemeral followup, ignoring HTTP errors."""
    try:
        await send_ephemeral_followup_error(interaction=interaction, message=message)
    except discord.HTTPException:
        logger.warning(
            "Failed to send ephemeral followup notice in server %s",
            _resolve_interaction_guild_id(interaction=interaction),
            exc_info=True,
        )


async def edit_ephemeral_deferred_error(*, interaction: discord.Interaction, message: str) -> None:
    """Replaces an ephemeral deferred loading response with a non-pinging error message."""
    try:
        await interaction.edit_original_response(
            content=message,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException:
        logger.warning(
            "Failed to edit deferred ephemeral response with error in server %s",
            _resolve_interaction_guild_id(interaction=interaction),
            exc_info=True,
        )


async def edit_original_view(
    *,
    interaction: discord.Interaction,
    view: discord.ui.View | discord.ui.LayoutView,
) -> None:
    """Edits the original deferred interaction response with `view` without pinging, stopping `view` on error."""
    try:
        await interaction.edit_original_response(
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except Exception:
        view.stop()
        raise


async def send_followup_view(
    *,
    interaction: discord.Interaction,
    view: discord.ui.View | discord.ui.LayoutView,
) -> discord.Message:
    """Sends a public followup `view` with `wait=True` and no mentions, stopping `view` on error."""
    try:
        return await interaction.followup.send(
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
            wait=True,
        )
    except Exception:
        view.stop()
        raise
