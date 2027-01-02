import logging
from collections.abc import Callable
from typing import Final, Literal, TypedDict, assert_never

import discord
from discord.ext import commands

from command_docs.profile import (
    PROFILE_COMMAND_DOCS,
    PROFILE_RESET_COMMAND_DOCS,
    PROFILE_SET_COMMAND_DOCS,
)
from data.metrics.constants import MetricOutcome
from domain.profile.errors import ProfileError
from domain.profile.validation import resolve_bio_update, resolve_nickname_update
from handlers.common import (
    is_authorized_admin,
    mark_mention_command_succeeded,
    reply_admin_group_usage,
    set_command_metric_outcome,
)
from services.profile.validation import resolve_image_update
from utils.constants import GUILD_ONLY_ERROR, RATE_LIMITED_ERROR
from utils.discord_text import escape_discord_text
from utils.interactions import send_non_pinging_reply
from views.profile.formatting import format_profile_error_message

logger = logging.getLogger(__name__)

MISSING_MEMBER_ERROR: Final[str] = "Could not find my member profile in this server."
NICK_FORBIDDEN_ERROR: Final[str] = (
    "I don't have permission to change my nickname in this server (requires Change Nickname)."
)
RESET_ALL_FORBIDDEN_ERROR: Final[str] = (
    "I don't have permission to reset my full server profile (changing nickname requires Change Nickname)."
)


class _ProfileEditKwargs(TypedDict, total=False):
    """Typed keyword arguments forwarded to `discord.Member.edit` for profile updates."""

    nick: str | None
    avatar: bytes | None
    banner: bytes | None
    bio: str | None


async def _authorize_and_get_bot_member_profile(
    *,
    context: commands.Context,
) -> tuple[discord.Guild, discord.Member] | None:
    """Authorizes admin access and returns `(guild, bot_member)`, or None after sending an error reply."""
    # Step 1: Verify server admin permissions before accessing guild member state.
    if not await is_authorized_admin(context=context):
        return None

    # Step 2: Defensively guard against missing guild (e.g. if the auth guard is bypassed or mocked).
    guild = context.guild
    if guild is None:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        await send_non_pinging_reply(context=context, message=GUILD_ONLY_ERROR)
        return None

    # Step 3: discord.py types Guild.me as non-optional Member, though uncached guilds and test stubs can yield None.
    bot_member_profile: discord.Member | None = getattr(guild, "me", None)
    if bot_member_profile is None:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.ERROR)
        logger.warning("Bot member missing from guild cache for server %s", guild.id)
        await send_non_pinging_reply(context=context, message=MISSING_MEMBER_ERROR)
        return None
    return guild, bot_member_profile


async def _apply_member_edit(
    *,
    context: commands.Context,
    guild_id: int,
    bot_member_profile: discord.Member,
    reason: str,
    success_message: str,
    forbidden_message: str,
    edit_fields: _ProfileEditKwargs,
) -> None:
    """Applies a per-server profile edit and sends user-friendly success or error feedback."""
    if not edit_fields:
        raise ValueError("At least one profile field must be specified.")

    try:
        await bot_member_profile.edit(**edit_fields, reason=reason)
    except discord.Forbidden:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        await send_non_pinging_reply(context=context, message=forbidden_message)
        return
    except discord.HTTPException as err:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.ERROR)
        if err.status == 429:
            logger.warning("Rate-limited while updating bot profile in server %s", guild_id)
            await send_non_pinging_reply(context=context, message=RATE_LIMITED_ERROR)
            return
        logger.exception("Discord HTTPException updating bot profile in server %s", guild_id)
        await send_non_pinging_reply(
            context=context,
            message="Couldn't update my server profile because of a Discord API error. Please try again.",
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
    resolved = await _authorize_and_get_bot_member_profile(context=context)
    if resolved is None:
        return
    guild, bot_member_profile = resolved

    try:
        resolved_value = resolved_fn()
    except ProfileError as err:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        await send_non_pinging_reply(context=context, message=format_profile_error_message(error=err))
        return

    edit_fields: _ProfileEditKwargs
    match field_name:
        case "nick":
            edit_fields = {"nick": resolved_value}
        case "bio":
            edit_fields = {"bio": resolved_value}
        case _:
            assert_never(field_name)

    success_message = (
        f"Updated my {label} for this server to **{escape_discord_text(text=resolved_value)}**."
        if include_value_in_reply
        else f"Updated my {label} for this server."
    )
    await _apply_member_edit(
        context=context,
        guild_id=guild.id,
        bot_member_profile=bot_member_profile,
        reason=f"Updated server {label} by {context.author} ({context.author.id})",
        success_message=success_message,
        forbidden_message=forbidden_message,
        edit_fields=edit_fields,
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
    resolved = await _authorize_and_get_bot_member_profile(context=context)
    if resolved is None:
        return
    guild, bot_member_profile = resolved

    try:
        image_bytes = await resolve_image_update(
            attachments=context.message.attachments,
            extra=extra,
            guild_id=guild.id,
            field_name=field_name,
        )
    except ProfileError as err:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        await send_non_pinging_reply(context=context, message=format_profile_error_message(error=err))
        return

    edit_fields: _ProfileEditKwargs
    match field_name:
        case "avatar":
            edit_fields = {"avatar": image_bytes}
        case "banner":
            edit_fields = {"banner": image_bytes}
        case _:
            assert_never(field_name)

    await _apply_member_edit(
        context=context,
        guild_id=guild.id,
        bot_member_profile=bot_member_profile,
        reason=f"Updated server {field_name} by {context.author} ({context.author.id})",
        success_message=f"Updated my {field_name} for this server.",
        forbidden_message=f"I don't have permission to update my {field_name} in this server.",
        edit_fields=edit_fields,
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
    resolved = await _authorize_and_get_bot_member_profile(context=context)
    if resolved is None:
        return
    guild, bot_member_profile = resolved

    edit_fields: _ProfileEditKwargs = {}
    for field_name in fields:
        match field_name:
            case "nick":
                edit_fields["nick"] = None
            case "avatar":
                edit_fields["avatar"] = None
            case "banner":
                edit_fields["banner"] = None
            case "bio":
                edit_fields["bio"] = None
            case _:
                assert_never(field_name)

    if fields == ("nick",):
        forbidden_message = NICK_FORBIDDEN_ERROR
    elif len(fields) > 1:
        forbidden_message = RESET_ALL_FORBIDDEN_ERROR
    else:
        forbidden_message = f"I don't have permission to reset my {label} in this server."

    await _apply_member_edit(
        context=context,
        guild_id=guild.id,
        bot_member_profile=bot_member_profile,
        reason=f"Reset server {label} by {context.author} ({context.author.id})",
        success_message=f"Reset my {label} to the global default for this server.",
        forbidden_message=forbidden_message,
        edit_fields=edit_fields,
    )
