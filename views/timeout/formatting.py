import math
from collections.abc import Sequence
from datetime import datetime
from typing import Final

import discord

from db.models import UserTimeout
from services.timeout.errors import (
    BotTimeoutTargetError,
    InvalidTimeoutDurationError,
    MissingCancelTargetError,
    SelfTimeoutCancelError,
    SelfTimeoutError,
    TimeoutMemberNotFoundError,
    TimeoutQuoteError,
    TimeoutServiceError,
    TimeoutUsageError,
    TimeoutUserNotFoundError,
)
from utils.text import format_code_preview, format_discord_timestamp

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


def _format_timeout_duration_error(*, error: InvalidTimeoutDurationError) -> str:
    """Formats a user-facing validation error for invalid timeout durations."""
    if error.reason == "missing":
        return "Please specify a timeout duration (e.g. `15mins` or `3 days`)."
    if error.reason == "missing_unit":
        safe_preview = format_code_preview(text=error.raw_value or "")
        return f"Please include a time unit with `{safe_preview}` (e.g. `15mins` or `3 days`)."
    if error.reason == "unparseable":
        safe_preview = format_code_preview(text=error.raw_value or "")
        return f"Could not understand duration `{safe_preview}`. Try something like `15mins` or `3 days`."
    if error.reason == "non_positive":
        return "Timeout duration must be greater than zero."
    if error.reason == "too_short":
        return "Timeout duration must be at least 1 minute."
    if error.reason == "too_long":
        return "Timeout duration cannot exceed 5 years."
    raise ValueError(f"Unsupported timeout duration error reason: {error.reason!r}")


def format_timeout_error_message(*, error: TimeoutServiceError) -> str:
    """Formats a user-facing error message for expected timeout domain and validation rejections."""
    if isinstance(error, TimeoutQuoteError):
        return "Invalid quote formatting in command arguments."
    if isinstance(error, InvalidTimeoutDurationError):
        return _format_timeout_duration_error(error=error)
    if isinstance(error, TimeoutMemberNotFoundError):
        safe_token = format_code_preview(text=error.token)
        if not error.has_duration:
            return f"Unknown timeout subcommand or member `{safe_token}`. Run `timeout` for usage."
        return f"Could not find server member `{safe_token}`."
    if isinstance(error, BotTimeoutTargetError):
        return "You cannot time out a bot."
    if isinstance(error, SelfTimeoutError):
        return "You cannot time out yourself."
    if isinstance(error, MissingCancelTargetError):
        return "Please specify the user whose timeout you want to cancel (e.g. `@user` or user ID)."
    if isinstance(error, TimeoutUserNotFoundError):
        return "Could not find that user. Mention the user or provide their user ID."
    if isinstance(error, SelfTimeoutCancelError):
        return "You cannot cancel your own timeout."
    if isinstance(error, TimeoutUsageError):
        if error.subcommand == "cancel":
            return "Usage: `timeout cancel @user`"
        if error.subcommand == "list":
            return "Usage: `timeout list`"
    raise TypeError(f"Unsupported timeout error type: {type(error).__name__}")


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
        f"> **{index}.** <@{timeout.user_id}> — until {format_discord_timestamp(timestamp=timeout.expires_at)}"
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
