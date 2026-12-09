import logging
from collections.abc import Callable
from typing import Final, Literal

import discord
from discord.ext import commands

from command_docs.profile import (
    PROFILE_COMMAND_DOCS,
    PROFILE_RESET_COMMAND_DOCS,
    PROFILE_SET_COMMAND_DOCS,
)
from data.metrics.constants import MetricOutcome
from handlers.common import (
    is_authorized_admin,
    mark_mention_command_succeeded,
    reply_admin_group_usage,
    set_command_metric_outcome,
)
from services.profile.errors import ProfileError
from services.profile.validation import resolve_bio_update, resolve_image_update, resolve_nickname_update
from utils.constants import RATE_LIMITED_ERROR
from utils.interactions import send_non_pinging_reply
from utils.text import escape_discord_text
from views.profile.formatting import format_profile_error_message

logger = logging.getLogger(__name__)

MISSING_MEMBER_ERROR: Final[str] = "Could not find my member profile in this server."
NICK_FORBIDDEN_ERROR: Final[str] = (
    "I don't have permission to change my nickname in this server (requires Change Nickname)."
)
RESET_ALL_FORBIDDEN_ERROR: Final[str] = (
    "I don't have permission to reset my full server profile (changing nickname requires Change Nickname)."
)


async def _get_bot_member_profile(*, context: commands.Context) -> discord.Member | None:
    """Returns the bot's cached Member for the guild, or None after sending an error reply."""
    bot_member_profile = context.guild.me
    if bot_member_profile is None:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.ERROR)
        logger.warning("Bot member missing from guild cache for server %s", context.guild.id)
        await send_non_pinging_reply(context=context, message=MISSING_MEMBER_ERROR)
        return None
    return bot_member_profile


async def _apply_member_edit(
    *,
    context: commands.Context,
    bot_member_profile: discord.Member,
    reason: str,
    success_message: str,
    forbidden_message: str,
    nick: str | None = discord.utils.MISSING,
    avatar: bytes | None = discord.utils.MISSING,
    banner: bytes | None = discord.utils.MISSING,
    bio: str | None = discord.utils.MISSING,
) -> None:
    """Applies a per-server profile edit and sends user-friendly success or error feedback."""
    edit_fields = {
        key: value
        for key, value in (("nick", nick), ("avatar", avatar), ("banner", banner), ("bio", bio))
        if value is not discord.utils.MISSING
    }
    try:
        await bot_member_profile.edit(**edit_fields, reason=reason)
    except discord.Forbidden:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        await send_non_pinging_reply(context=context, message=forbidden_message)
        return
    except discord.HTTPException as err:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.ERROR)
        if err.status == 429:
            logger.warning("Rate-limited while updating bot profile in server %s", context.guild.id)
            await send_non_pinging_reply(context=context, message=RATE_LIMITED_ERROR)
            return
        logger.exception("Discord HTTPException updating bot profile in server %s", context.guild.id)
        await send_non_pinging_reply(
            context=context,
            message="Failed to update my server profile due to a Discord API error. Please try again.",
        )
        return

    mark_mention_command_succeeded(context=context)
    await send_non_pinging_reply(context=context, message=success_message)


async def _handle_profile_set_text_field(
    *,
    bot: commands.Bot,
    context: commands.Context,
    field_name: Literal["nick", "bio"],
    label: str,
    resolved_fn: Callable[[], str],
    forbidden_message: str,
    include_value_in_reply: bool = False,
) -> None:
    """Shared handler for `profile set nick` and `profile set bio` commands."""
    if not await is_authorized_admin(context=context):
        return

    bot_member_profile = await _get_bot_member_profile(context=context)
    if bot_member_profile is None:
        return

    try:
        resolved_value = resolved_fn()
    except ProfileError as err:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        await send_non_pinging_reply(context=context, message=format_profile_error_message(error=err))
        return

    success_message = (
        f"Updated my {label} for this server to **{escape_discord_text(text=resolved_value)}**."
        if include_value_in_reply
        else f"Updated my {label} for this server."
    )
    edit_kwargs: dict[str, str] = {field_name: resolved_value}
    await _apply_member_edit(
        context=context,
        bot_member_profile=bot_member_profile,
        reason=f"Updated server {label} by {context.author} ({context.author.id})",
        success_message=success_message,
        forbidden_message=forbidden_message,
        **edit_kwargs,
    )


async def handle_profile_usage(*, bot: commands.Bot, context: commands.Context) -> None:
    """Authorizes admin access and replies with the `@bot profile` usage embed."""
    await reply_admin_group_usage(
        bot=bot,
        context=context,
        doc=PROFILE_COMMAND_DOCS,
        command_path="profile",
    )


async def handle_profile_set_usage(*, bot: commands.Bot, context: commands.Context) -> None:
    """Authorizes admin access and replies with the `@bot profile set` usage embed."""
    await reply_admin_group_usage(
        bot=bot,
        context=context,
        doc=PROFILE_SET_COMMAND_DOCS,
        command_path="profile set",
    )


async def handle_profile_reset_usage(*, bot: commands.Bot, context: commands.Context) -> None:
    """Authorizes admin access and replies with the `@bot profile reset` usage embed."""
    await reply_admin_group_usage(
        bot=bot,
        context=context,
        doc=PROFILE_RESET_COMMAND_DOCS,
        command_path="profile reset",
    )


async def handle_profile_set_image(
    *,
    bot: commands.Bot,
    context: commands.Context,
    field_name: Literal["avatar", "banner"],
    extra: str | None,
) -> None:
    """Handles `profile set avatar` and `profile set banner` commands."""
    if not await is_authorized_admin(context=context):
        return

    bot_member_profile = await _get_bot_member_profile(context=context)
    if bot_member_profile is None:
        return

    try:
        image_bytes = await resolve_image_update(
            attachments=context.message.attachments,
            extra=extra,
            guild_id=context.guild.id,
            field_name=field_name,
        )
    except ProfileError as err:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        await send_non_pinging_reply(context=context, message=format_profile_error_message(error=err))
        return

    edit_kwargs: dict[str, bytes] = {field_name: image_bytes}
    await _apply_member_edit(
        context=context,
        bot_member_profile=bot_member_profile,
        reason=f"Updated server {field_name} by {context.author} ({context.author.id})",
        success_message=f"Updated my {field_name} for this server.",
        forbidden_message=f"I don't have permission to update my {field_name} in this server.",
        **edit_kwargs,
    )


async def handle_profile_set_nick(
    *,
    bot: commands.Bot,
    context: commands.Context,
    nickname: str | None,
) -> None:
    """Handles `profile set nick` commands."""
    await _handle_profile_set_text_field(
        bot=bot,
        context=context,
        field_name="nick",
        label="nickname",
        resolved_fn=lambda: resolve_nickname_update(nickname=nickname),
        forbidden_message=NICK_FORBIDDEN_ERROR,
        include_value_in_reply=True,
    )


async def handle_profile_set_bio(
    *,
    bot: commands.Bot,
    context: commands.Context,
    bio: str | None,
) -> None:
    """Handles `profile set bio` commands."""
    await _handle_profile_set_text_field(
        bot=bot,
        context=context,
        field_name="bio",
        label="bio",
        resolved_fn=lambda: resolve_bio_update(bio=bio),
        forbidden_message="I don't have permission to update my bio in this server.",
    )


async def handle_profile_reset_fields(
    *,
    bot: commands.Bot,
    context: commands.Context,
    fields: tuple[Literal["nick", "avatar", "banner", "bio"], ...],
    label: str,
) -> None:
    """Handles `profile reset <field>` and `profile reset all` commands."""
    if not await is_authorized_admin(context=context):
        return

    bot_member_profile = await _get_bot_member_profile(context=context)
    if bot_member_profile is None:
        return

    if fields == ("nick",):
        forbidden_message = NICK_FORBIDDEN_ERROR
    elif len(fields) > 1:
        forbidden_message = RESET_ALL_FORBIDDEN_ERROR
    else:
        forbidden_message = f"I don't have permission to reset my {label} in this server."

    edit_kwargs: dict[str, None] = dict.fromkeys(fields, None)
    await _apply_member_edit(
        context=context,
        bot_member_profile=bot_member_profile,
        reason=f"Reset server {label} by {context.author} ({context.author.id})",
        success_message=f"Reset my {label} to the global default for this server.",
        forbidden_message=forbidden_message,
        **edit_kwargs,
    )
