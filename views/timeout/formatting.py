import math
from collections.abc import Sequence
from datetime import datetime
from typing import Final, assert_never

import discord

from data.timeout.models import UserTimeout
from services.timeout.errors import TimeoutErrorCode, TimeoutErrorContext, TimeoutServiceError
from utils.duration import DurationErrorCode, DurationErrorContext
from utils.text import format_code_preview, format_discord_timestamp
from views.common import format_duration_error

TIMEOUT_LIST_PAGE_SIZE: Final[int] = 10


def format_timeout_applied_message(*, user_id: str | int, expires_at: datetime) -> str:
    """Formats the confirmation message shown when a member is timed out."""
    formatted_end = format_discord_timestamp(timestamp=expires_at)
    return f"<@{user_id}> has been timed out until {formatted_end}."


def format_timeout_canceled_message(*, user_id: str | int) -> str:
    """Formats the confirmation message shown when a user's timeout is canceled."""
    return f"<@{user_id}>'s timeout has been canceled."


def format_timeout_not_active_message(*, user_id: str | int) -> str:
    """Formats the notice shown when attempting to cancel a timeout for a user who is not timed out."""
    return f"<@{user_id}> is not currently timed out."


def format_timeout_error_message(*, error: TimeoutServiceError) -> str:
    """Formats a user-facing error message for expected timeout domain and validation rejections."""
    if not isinstance(error, TimeoutServiceError):
        raise TypeError(f"Unsupported timeout error: {type(error).__name__}")

    if isinstance(error.code, DurationErrorCode):
        if not isinstance(error.context, DurationErrorContext):
            raise TypeError(f"Unsupported timeout error: {type(error).__name__} ({error.code!r})")
        return format_duration_error(
            code=error.code,
            context=error.context,
            label="Timeout",
            examples="`15mins` or `3 days`",
        )

    if not isinstance(error.code, TimeoutErrorCode) or not isinstance(error.context, TimeoutErrorContext):
        raise TypeError(f"Unsupported timeout error: {type(error).__name__} ({error.code!r})")

    ctx = error.context
    match error.code:
        case TimeoutErrorCode.INVALID_QUOTES:
            return "Invalid quote formatting in command arguments."
        case TimeoutErrorCode.MEMBER_NOT_FOUND:
            safe_token = format_code_preview(text=ctx.token or "")
            if not ctx.has_duration:
                return f"Unknown timeout subcommand or member `{safe_token}`. Run `timeout` for usage."
            return f"Could not find server member `{safe_token}`."
        case TimeoutErrorCode.BOT_TARGET:
            target_label = "a system account" if ctx.is_system else "a bot"
            return f"You cannot time out {target_label}."
        case TimeoutErrorCode.SELF_TIMEOUT:
            return "You cannot time out yourself."
        case TimeoutErrorCode.MISSING_CANCEL_TARGET:
            return "Please specify the user whose timeout you want to cancel (e.g. `@user` or user ID)."
        case TimeoutErrorCode.USER_NOT_FOUND:
            return "Could not find that user. Mention the user or provide their user ID."
        case TimeoutErrorCode.SELF_CANCEL:
            return "You cannot cancel your own timeout."
        case TimeoutErrorCode.INVALID_USAGE:
            if ctx.subcommand == "cancel":
                return "Usage: `timeout cancel @user`"
            if ctx.subcommand == "list":
                return "Usage: `timeout list`"
            raise ValueError(f"Unsupported timeout usage subcommand: {ctx.subcommand!r}")
        case _:
            assert_never(error.code)


def build_timeout_list_embed(
    *,
    timeouts: Sequence[UserTimeout],
    embed_color: int,
    page: int = 0,
    page_size: int = TIMEOUT_LIST_PAGE_SIZE,
) -> discord.Embed:
    """Builds a vertical Embed displaying a single page of active server timeouts."""
    if page_size <= 0:
        raise ValueError("page_size must be positive")

    if not timeouts:
        return discord.Embed(
            title="Active Timeouts",
            description="No users are currently timed out.",
            color=embed_color,
        )

    total_count = len(timeouts)
    total_pages = math.ceil(total_count / page_size)
    clamped_page = max(0, min(page, total_pages - 1))
    start = clamped_page * page_size
    end = start + page_size

    lines = [
        f"> **{index}.** <@{timeout.user_id}> (until {format_discord_timestamp(timestamp=timeout.expires_at)})"
        for index, timeout in enumerate(timeouts[start:end], start=start + 1)
    ]

    embed = discord.Embed(
        title="Active Timeouts",
        description="\n".join(lines),
        color=embed_color,
    )
    noun = "timeout" if total_count == 1 else "timeouts"
    if total_pages > 1:
        embed.set_footer(text=f"Page {clamped_page + 1} of {total_pages} • {total_count} active {noun}")
    else:
        embed.set_footer(text=f"{total_count} active {noun}")
    return embed
