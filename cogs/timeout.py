from typing import Final

from discord.ext import commands

from cogs._admin import AdminMentionCog
from services.timeout.actions import (
    apply_mention_timeout,
    cancel_mention_timeout,
    list_server_timeouts,
)
from services.timeout.errors import TimeoutServiceError
from utils.documentation import CommandDoc, build_command_usage_embed, get_bot_mention_label
from utils.interactions import send_non_pinging_reply
from views.timeout.formatting import (
    TIMEOUT_LIST_PAGE_SIZE,
    build_timeout_list_embed,
    format_timeout_applied_message,
    format_timeout_canceled_message,
    format_timeout_error_message,
    format_timeout_not_active_message,
)
from views.timeout.list_view import TimeoutListView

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


class TimeoutCog(AdminMentionCog):
    """Mention commands for timing users out from using bot commands."""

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
            await send_non_pinging_reply(context=context, embed=embed)
            return

        try:
            result = await apply_mention_timeout(
                db=self.bot.db,
                context=context,
                args=args,
            )
        except TimeoutServiceError as err:
            await send_non_pinging_reply(
                context=context,
                message=format_timeout_error_message(error=err),
            )
            return

        await send_non_pinging_reply(
            context=context,
            message=format_timeout_applied_message(
                user_id=result.timeout.user_id,
                expires_at=result.timeout.expires_at,
            ),
        )

    @timeout_group.command(name="cancel")
    async def cancel_timeout(self, context: commands.Context, *, target: str | None = None) -> None:
        """Ends a user's active timeout early."""
        if not await self._is_authorized_admin(context=context):
            return

        try:
            result = await cancel_mention_timeout(
                db=self.bot.db,
                context=context,
                target=target,
            )
        except TimeoutServiceError as err:
            await send_non_pinging_reply(
                context=context,
                message=format_timeout_error_message(error=err),
            )
            return

        message = (
            format_timeout_canceled_message(user_id=result.user_id)
            if result.canceled
            else format_timeout_not_active_message(user_id=result.user_id)
        )
        await send_non_pinging_reply(context=context, message=message)

    @timeout_group.command(name="list")
    async def list_timeouts(self, context: commands.Context, *, extra: str | None = None) -> None:
        """Lists all currently timed-out users and when their timeouts expire."""
        config = await self._authorize_guild_admin_config(context=context)
        if config is None:
            return

        try:
            timeouts = await list_server_timeouts(
                db=self.bot.db,
                guild_id=context.guild.id,
                extra=extra,
            )
        except TimeoutServiceError as err:
            await send_non_pinging_reply(
                context=context,
                message=format_timeout_error_message(error=err),
            )
            return

        embed_color = config.embed_color.hex_value
        if len(timeouts) <= TIMEOUT_LIST_PAGE_SIZE:
            embed = build_timeout_list_embed(
                timeouts=timeouts,
                embed_color=embed_color,
            )
            await send_non_pinging_reply(context=context, embed=embed)
            return

        view = TimeoutListView(
            db=self.bot.db,
            author_id=context.author.id,
            timeouts=timeouts,
            embed_color=embed_color,
        )
        view.message = await send_non_pinging_reply(
            context=context,
            embed=view.build_current_embed(),
            view=view,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TimeoutCog(bot))
