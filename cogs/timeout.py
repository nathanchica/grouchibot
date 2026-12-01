import logging
import re
from datetime import UTC, datetime
from typing import Final

import discord
from discord.ext import commands
from discord.ext.commands.view import StringView

from cogs._admin import AdminMentionCog
from db import (
    ServerConfig,
    UserTimeout,
    cancel_user_timeout,
    get_server_config,
    list_active_timeouts,
    set_user_timeout,
)
from utils.documentation import CommandDoc, build_command_usage_embed, get_bot_mention_label
from utils.duration import parse_timeout_duration
from utils.text import escape_discord_text
from utils.timeouts import format_discord_timestamp
from utils.user import is_bot_or_system_user

logger = logging.getLogger(__name__)

_SNOWFLAKE_OR_MENTION_RE: Final[re.Pattern[str]] = re.compile(r"^(?:<@!?)?([0-9]{15,22})>?$")
_MAX_EMBED_DESCRIPTION_CHARS: Final[int] = 3900
_MAX_TOKEN_PREVIEW_LENGTH: Final[int] = 48

TIMEOUT_SAVE_ERROR: Final[str] = "Failed to save timeout due to a database error. Please try again later."
TIMEOUT_CANCEL_ERROR: Final[str] = "Failed to cancel timeout due to a database error. Please try again later."
TIMEOUT_LIST_ERROR: Final[str] = "Failed to load active timeouts due to a database error. Please try again later."

TIMEOUT_COMMAND_DOCS: Final[CommandDoc] = CommandDoc(
    name="timeout",
    summary="Time out users from using bot commands, cancel active timeouts, or list timed-out users.",
    children=(
        CommandDoc(
            name="@user <time>",
            summary="Time out a member from bot commands (e.g. `15mins`, `3 days`; min 1 minute, max 5 years).",
        ),
        CommandDoc(
            name="cancel",
            args="@user",
            summary="End a user's active timeout early.",
        ),
        CommandDoc(
            name="list",
            summary="List all currently timed-out users and when their timeouts end.",
        ),
    ),
)


def _preview_token(*, token: str) -> str:
    truncated = f"{token[:_MAX_TOKEN_PREVIEW_LENGTH]}..." if len(token) > _MAX_TOKEN_PREVIEW_LENGTH else token
    return escape_discord_text(text=truncated)


def _split_first_token(*, raw_text: str) -> tuple[str, str]:
    """Splits the first shell/mention-quoted token from the remainder of `raw_text`."""
    view = StringView(raw_text.strip())
    try:
        first_token = view.get_quoted_word()
    except commands.ArgumentParsingError as err:
        raise ValueError("Invalid quote formatting in command arguments.") from err
    if not first_token:
        return "", ""
    view.skip_ws()
    remainder = view.read_rest().strip()
    return first_token, remainder


def _build_timeout_list_embed(*, timeouts: list[UserTimeout], embed_color: int) -> discord.Embed:
    """Builds a vertical Embed listing currently active server timeouts."""
    if not timeouts:
        return discord.Embed(
            title="Active Bot Timeouts",
            description="No users are currently timed out.",
            color=embed_color,
        )

    lines: list[str] = []
    current_length = 0
    truncated_count = 0

    for index, timeout in enumerate(timeouts, start=1):
        line = f"> **{index}.** <@{timeout.user_id}> — until {format_discord_timestamp(timestamp=timeout.expires_at)}"
        added_length = len(line) + (1 if lines else 0)
        if current_length + added_length > _MAX_EMBED_DESCRIPTION_CHARS:
            truncated_count = len(timeouts) - (index - 1)
            break
        lines.append(line)
        current_length += added_length

    if truncated_count > 0:
        lines.append(f"\n*...and {truncated_count} more active timeout(s).*")

    embed = discord.Embed(
        title="Active Bot Timeouts",
        description="\n".join(lines),
        color=embed_color,
    )
    noun = "timeout" if len(timeouts) == 1 else "timeouts"
    embed.set_footer(text=f"{len(timeouts)} active {noun}")
    return embed


class TimeoutCog(AdminMentionCog):
    """Mention commands for timing users out from using bot commands."""

    async def _fetch_server_config(self, *, server_id: str) -> ServerConfig:
        return await get_server_config(db=self.bot.db, server_id=server_id)

    async def _resolve_member(self, *, context: commands.Context, token: str) -> discord.Member | None:
        try:
            return await commands.MemberConverter().convert(context, token)
        except commands.BadArgument:
            return None

    async def _resolve_cancel_target_id(self, *, context: commands.Context, token: str) -> str | None:
        """Resolves a target user ID for `timeout cancel`, supporting mentions, raw IDs, members, or users."""
        match = _SNOWFLAKE_OR_MENTION_RE.fullmatch(token.strip())
        if match is not None:
            return match.group(1)

        member = await self._resolve_member(context=context, token=token)
        if member is not None:
            return str(member.id)

        try:
            user = await commands.UserConverter().convert(context, token)
            return str(user.id)
        except commands.BadArgument:
            return None

    @commands.group(name="timeout", invoke_without_command=True, case_insensitive=True)
    async def timeout_group(self, context: commands.Context, *, args: str | None = None) -> None:
        """Times out a member for a duration, or displays usage when called without arguments."""
        config = await self._authorize_guild_admin_config(context=context)
        if config is None:
            return

        if args is None or not args.strip():
            embed = build_command_usage_embed(
                doc=TIMEOUT_COMMAND_DOCS,
                bot_label=get_bot_mention_label(bot=self.bot, guild=context.guild),
                command_path="timeout",
                color=config.embed_color.hex_value,
            )
            await self._reply(context=context, embed=embed)
            return

        try:
            target_token, duration_str = _split_first_token(raw_text=args)
        except ValueError as err:
            await self._reply(context=context, message=str(err))
            return

        target = await self._resolve_member(context=context, token=target_token)
        if target is None:
            safe_token = _preview_token(token=target_token)
            if not duration_str:
                await self._reply(
                    context=context,
                    message=f"Unknown timeout subcommand or member `{safe_token}`. Run `timeout` for usage.",
                )
            else:
                await self._reply(context=context, message=f"Could not find server member `{safe_token}`.")
            return

        if is_bot_or_system_user(target):
            await self._reply(context=context, message="You cannot time out a bot.")
            return

        if target.id == context.author.id:
            await self._reply(context=context, message="You cannot time out yourself.")
            return

        try:
            duration = parse_timeout_duration(raw_duration=duration_str)
        except ValueError as err:
            await self._reply(context=context, message=str(err))
            return

        expires_at = datetime.now(UTC) + duration
        try:
            saved = await set_user_timeout(
                db=self.bot.db,
                server_id=str(context.guild.id),
                user_id=str(target.id),
                moderator_id=str(context.author.id),
                expires_at=expires_at,
            )
        except Exception:
            logger.exception("Failed to save timeout for user %s in server %s", target.id, context.guild.id)
            await self._reply(context=context, message=TIMEOUT_SAVE_ERROR)
            return

        formatted_end = format_discord_timestamp(timestamp=saved.expires_at)
        await self._reply(
            context=context,
            message=f"<@{target.id}> has been timed out until {formatted_end}.",
        )

    @timeout_group.command(name="cancel")
    async def cancel_timeout(self, context: commands.Context, *, target: str | None = None) -> None:
        """Ends a user's active timeout early."""
        if not await self._authorize_guild_admin(context=context):
            return

        if target is None or not target.strip():
            await self._reply(
                context=context,
                message="Please specify the user whose timeout you want to cancel (e.g. `@user` or user ID).",
            )
            return

        try:
            target_token, remainder = _split_first_token(raw_text=target)
        except ValueError as err:
            await self._reply(context=context, message=str(err))
            return

        if remainder:
            await self._reply(context=context, message="Usage: `timeout cancel @user`")
            return

        target_id = await self._resolve_cancel_target_id(context=context, token=target_token)
        if target_id is None:
            await self._reply(
                context=context,
                message="Could not find that user. Mention the user or provide their user ID.",
            )
            return

        if target_id == str(context.author.id):
            await self._reply(context=context, message="You cannot cancel your own timeout.")
            return

        try:
            removed = await cancel_user_timeout(
                db=self.bot.db,
                server_id=str(context.guild.id),
                user_id=target_id,
            )
        except Exception:
            logger.exception("Failed to cancel timeout for user %s in server %s", target_id, context.guild.id)
            await self._reply(context=context, message=TIMEOUT_CANCEL_ERROR)
            return

        if removed is None:
            await self._reply(context=context, message=f"<@{target_id}> is not currently timed out.")
            return

        await self._reply(context=context, message=f"<@{target_id}>'s timeout has been canceled.")

    @timeout_group.command(name="list")
    async def list_timeouts(self, context: commands.Context, *, extra: str | None = None) -> None:
        """Lists all currently timed-out users and when their timeouts expire."""
        config = await self._authorize_guild_admin_config(context=context)
        if config is None:
            return

        if extra is not None and extra.strip():
            await self._reply(context=context, message="Usage: `timeout list`")
            return

        try:
            timeouts = await list_active_timeouts(
                db=self.bot.db,
                server_id=str(context.guild.id),
            )
        except Exception:
            logger.exception("Failed to list active timeouts in server %s", context.guild.id)
            await self._reply(context=context, message=TIMEOUT_LIST_ERROR)
            return

        embed = _build_timeout_list_embed(
            timeouts=timeouts,
            embed_color=config.embed_color.hex_value,
        )
        await self._reply(context=context, embed=embed)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TimeoutCog(bot))
