import logging
from collections.abc import Sequence
from enum import StrEnum
from typing import Any, Final

import discord
from discord.ext import commands

logger = logging.getLogger(__name__)

SLASH_DEFER_POLICY_EXTRA_KEY: Final[str] = "defer_policy"
_DEFERRED_MODE_KEY: Final[str] = "_grouchibot_deferred_mode"


class SlashDeferPolicy(StrEnum):
    """How `GrouchiCommandTree` defers an application command before running restriction checks."""

    PUBLIC = "public"
    EPHEMERAL = "ephemeral"
    NONE = "none"
    EPHEMERAL_UNLESS_PUBLIC = "ephemeral_unless_public"
    PUBLIC_IF_USER = "public_if_user"
    EPHEMERAL_IF_USER = "ephemeral_if_user"
    PUBLIC_IN_BOUND_ROTATION = "public_in_bound_rotation"
    PUBLIC_IN_RUNNING_ROTATION = "public_in_running_rotation"


def slash_defer_extras(policy: SlashDeferPolicy) -> dict[str, SlashDeferPolicy]:
    """Returns `app_commands.command(extras=...)` metadata tagging a command's `SlashDeferPolicy`."""
    return {SLASH_DEFER_POLICY_EXTRA_KEY: policy}


class DeferredNoticeMode(StrEnum):
    """How an interaction was deferred, determining how private notices and errors must respond."""

    NONE = "none"
    MESSAGE_UPDATE = "message_update"
    PUBLIC_THINKING = "public_thinking"
    EPHEMERAL_THINKING = "ephemeral_thinking"


def set_interaction_deferred_mode(*, interaction: discord.Interaction, mode: DeferredNoticeMode) -> None:
    """Stores `mode` on `interaction` (`extras` dict when present, else attribute)."""
    extras = getattr(interaction, "extras", None)
    if isinstance(extras, dict):
        extras[_DEFERRED_MODE_KEY] = mode
        return
    setattr(interaction, _DEFERRED_MODE_KEY, mode)


def get_interaction_deferred_mode(*, interaction: discord.Interaction) -> DeferredNoticeMode:
    """Returns the stored `DeferredNoticeMode` for `interaction`, defaulting to `NONE`."""
    extras = getattr(interaction, "extras", None)
    value = (
        extras.get(_DEFERRED_MODE_KEY) if isinstance(extras, dict) else getattr(interaction, _DEFERRED_MODE_KEY, None)
    )
    return value if isinstance(value, DeferredNoticeMode) else DeferredNoticeMode.NONE


async def ensure_interaction_deferred(
    *,
    interaction: discord.Interaction,
    ephemeral: bool | None = None,
) -> DeferredNoticeMode:
    """Defers `interaction` once if not already done, recording and returning its `DeferredNoticeMode`."""
    is_done = getattr(interaction.response, "is_done", None)
    if callable(is_done) and is_done() is True:
        return get_interaction_deferred_mode(interaction=interaction)

    if ephemeral is None:
        await interaction.response.defer()
        mode = DeferredNoticeMode.PUBLIC_THINKING
    else:
        await interaction.response.defer(ephemeral=ephemeral)
        mode = DeferredNoticeMode.EPHEMERAL_THINKING if ephemeral else DeferredNoticeMode.PUBLIC_THINKING
    set_interaction_deferred_mode(interaction=interaction, mode=mode)
    return mode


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

    kwargs: dict[str, Any] = {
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


async def delete_deferred_public_placeholder(
    *,
    interaction: discord.Interaction,
    log: logging.Logger | None = None,
) -> bool:
    """Deletes a deferred public thinking placeholder so a subsequent followup can stay ephemeral."""
    active_log = log or logger
    try:
        await interaction.delete_original_response()
    except discord.NotFound:
        return True
    except discord.HTTPException as err:
        # Discord turns a followup on an undeleted public defer into a public message, so abort on failure.
        active_log.warning(
            "Failed to delete deferred response (status=%s); skipping ephemeral followup to keep reply private",
            err.status,
        )
        return False
    return True


async def send_ephemeral_followup_error(*, interaction: discord.Interaction, message: str) -> None:
    """Deletes the deferred public thinking placeholder and sends an ephemeral error followup."""
    if not await delete_deferred_public_placeholder(interaction=interaction):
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


async def send_deferred_error(
    *,
    interaction: discord.Interaction,
    message: str,
    is_ephemeral: bool,
) -> None:
    """Routes a deferred error reply to edit the ephemeral placeholder or replace the public defer privately."""
    if is_ephemeral:
        await edit_ephemeral_deferred_error(interaction=interaction, message=message)
        return
    await send_ephemeral_followup_notice(interaction=interaction, message=message)


async def send_deferred_ephemeral_notice(
    *,
    interaction: discord.Interaction,
    message: str,
    deferred_mode: DeferredNoticeMode = DeferredNoticeMode.NONE,
) -> None:
    """Sends a private notice respecting how `interaction` was deferred (deleting/editing thinking states)."""
    if deferred_mode is DeferredNoticeMode.PUBLIC_THINKING:
        await send_ephemeral_followup_notice(interaction=interaction, message=message)
        return
    if deferred_mode is DeferredNoticeMode.EPHEMERAL_THINKING:
        await edit_ephemeral_deferred_error(interaction=interaction, message=message)
        return
    await send_ephemeral_notice(interaction=interaction, message=message)


async def edit_original_view(
    *,
    interaction: discord.Interaction,
    view: discord.ui.View | discord.ui.LayoutView,
    allowed_mentions: discord.AllowedMentions | None = None,
) -> None:
    """Edits the original deferred interaction response with `view`, defaulting to no mentions."""
    resolved_mentions = allowed_mentions if allowed_mentions is not None else discord.AllowedMentions.none()
    try:
        await interaction.edit_original_response(
            view=view,
            allowed_mentions=resolved_mentions,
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
