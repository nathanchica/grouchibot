import logging

import discord
from discord.ext import commands

from command_docs.user_characters import CHARACTERS_COMMAND_DOCS
from data.metrics.constants import MetricOutcome
from domain.classicrank.errors import ClassicRankError
from domain.errors import AdminPermissionError
from domain.user_characters.errors import UserCharactersError
from domain.user_characters.parser import (
    is_admin_parse_error,
    parse_user_characters_command_syntax,
    parse_who_character_name,
    resolve_mention_error_action,
)
from handlers.common import (
    is_authorized_admin,
    mark_mention_command_succeeded,
    reply_mention_usage,
    set_command_metric_outcome,
    set_mention_metric_command,
    validate_mention_guild,
)
from handlers.user_characters.common import record_classicrank_error_outcome
from services.classicrank.actions import lookup_classicrank_character
from services.common import get_embed_color
from services.context import GuildContext
from services.user_characters.actions import (
    load_server_characters,
    load_user_characters,
    lookup_server_character_owner,
    prepare_add_user_character,
    remove_user_character,
)
from services.user_characters.parser import (
    ParsedUserCharactersMentionCommand,
    resolve_user_characters_mention_command,
)
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR
from utils.interactions import send_non_pinging_reply
from views.context import ViewContext
from views.roster import CharacterRosterView
from views.user_characters.character_view import CharacterView
from views.user_characters.confirm_view import CharacterRegisterConfirmView
from views.user_characters.formatting import (
    build_user_characters_list_embed,
    format_character_removed_message,
    format_character_who_message,
    format_classicrank_error_message,
    format_user_characters_error_message,
)
from views.user_characters.list_view import build_server_characters_list_view

logger = logging.getLogger(__name__)


async def _send_mention_view_reply(
    *,
    context: commands.Context,
    view: CharacterRosterView | CharacterRegisterConfirmView,
) -> None:
    """Replies with an interactive view and wires up timeout tracking or error metrics."""
    sent = await send_non_pinging_reply(context=context, view=view)
    if sent is None:
        view.stop()
        set_command_metric_outcome(target=context, outcome=MetricOutcome.ERROR)
        return
    view.message = sent
    mark_mention_command_succeeded(context=context)


async def _send_mention_who_reply(
    *,
    bot: commands.Bot,
    context: commands.Context,
    character_name: str,
) -> None:
    """Looks up a character's owner in the current server and sends a non-pinging plain-text reply."""
    ctx = GuildContext.from_command(context=context, bot=bot)
    try:
        result = await lookup_server_character_owner(ctx=ctx, raw_name=character_name)
    except discord.HTTPException:
        # Catch transient Discord member-fetch errors here so callers still get a generic error reply
        # instead of falling through silently to the default command error hook.
        set_command_metric_outcome(target=context, outcome=MetricOutcome.ERROR)
        logger.exception("Failed to look up character owner for %r in server %s", character_name, ctx.guild_id)
        await send_non_pinging_reply(context=context, message=GENERIC_ERROR)
        return
    sent = await send_non_pinging_reply(
        context=context,
        message=format_character_who_message(result=result),
    )
    if sent is None:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.ERROR)
        return
    mark_mention_command_succeeded(context=context)


async def _dispatch_mention_characters_action(
    *,
    bot: commands.Bot,
    context: commands.Context,
    command: ParsedUserCharactersMentionCommand,
    raw_args: str | None,
) -> None:
    """Executes a validated `@grouchibot characters ...` action and replies in-channel."""
    action = command.action

    if action == "help":
        sent = await reply_mention_usage(
            bot=bot,
            context=context,
            doc=CHARACTERS_COMMAND_DOCS,
            command_path="characters",
        )
        if sent is None:
            set_command_metric_outcome(target=context, outcome=MetricOutcome.ERROR)
            return
        if raw_args is not None and bool(raw_args.strip()):
            mark_mention_command_succeeded(context=context)
        return

    ctx = GuildContext.from_command(context=context, bot=bot)

    if action == "list":
        # Branch 1: No target user mentioned -> show paginated server-wide character roster ordered by level.
        if command.target_member is None:
            server_snapshot = await load_server_characters(ctx=ctx)
            embed_color = await get_embed_color(guild_id=ctx.guild_id)
            view_ctx = ViewContext.from_command(
                context=context,
                bot=bot,
                embed_color=embed_color,
            )
            view = build_server_characters_list_view(
                view_ctx=view_ctx,
                snapshot=server_snapshot,
            )
            await _send_mention_view_reply(context=context, view=view)
            return

        # Branch 2: Target member mentioned -> show that member's registered characters in insert order.
        target = command.target_member
        is_self = target.id == context.author.id
        snapshot = await load_user_characters(
            user=target,
            use_cache=True,
            include_classicrank=True,
            ctx=ctx,
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
        embed = build_user_characters_list_embed(
            snapshot=snapshot,
            target=target,
            is_self=is_self,
            embed_color=embed_color,
        )
        sent = await send_non_pinging_reply(context=context, embed=embed)
        if sent is None:
            set_command_metric_outcome(target=context, outcome=MetricOutcome.ERROR)
            return
        mark_mention_command_succeeded(context=context)
        return

    if action in {"add", "admin_add"}:
        is_admin = action == "admin_add"
        target = command.target_member if is_admin else None
        if command.character_name is None or (is_admin and target is None):
            raise ValueError(f"character_name and target_member are required for mention action {action!r}")

        prepared = await prepare_add_user_character(
            user=target if target is not None else context.author,
            actor=context.author,
            raw_name=command.character_name,
            ctx=ctx,
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
        view_ctx = ViewContext.from_command(
            context=context,
            bot=bot,
            embed_color=embed_color,
        )
        view = CharacterRegisterConfirmView(
            view_ctx=view_ctx,
            prepared=prepared,
            target_user=target,
        )
        await _send_mention_view_reply(context=context, view=view)
        return

    if action in {"remove", "admin_remove"}:
        is_admin = action == "admin_remove"
        target = command.target_member if is_admin else None
        if command.character_name is None or (is_admin and target is None):
            raise ValueError(f"character_name and target_member are required for mention action {action!r}")

        result = await remove_user_character(
            user=target if target is not None else context.author,
            actor=context.author,
            raw_name=command.character_name,
            ctx=ctx,
        )
        mark_mention_command_succeeded(context=context)
        await send_non_pinging_reply(
            context=context,
            message=format_character_removed_message(
                result=result,
                target_user_id=target.id if target is not None else None,
            ),
        )
        return

    if action == "view":
        if command.character_name is None:
            raise ValueError("character_name is required for mention action 'view'")
        result = await lookup_classicrank_character(name=command.character_name)
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
        view = CharacterView(result=result, embed_color=embed_color)
        sent = await send_non_pinging_reply(context=context, view=view)
        if sent is None:
            set_command_metric_outcome(target=context, outcome=MetricOutcome.ERROR)
            return
        mark_mention_command_succeeded(context=context)
        return

    if action == "who":
        if command.character_name is None:
            raise ValueError("character_name is required for mention action 'who'")
        await _send_mention_who_reply(bot=bot, context=context, character_name=command.character_name)
        return

    raise ValueError(f"Unsupported user characters mention action: {action!r}")


async def handle_mention_characters(
    *,
    bot: commands.Bot,
    context: commands.Context,
    args: str | None = None,
) -> None:
    """Handles `@grouchibot characters [chars] ...` mention commands."""
    if not await validate_mention_guild(context=context):
        return

    try:
        syntax = parse_user_characters_command_syntax(args=args, author_id=context.author.id)
    except UserCharactersError as err:
        resolved_action = resolve_mention_error_action(error=err)
        if resolved_action is not None:
            set_mention_metric_command(context=context, command_key=f"characters.{resolved_action}")
        if is_admin_parse_error(error=err) and not await is_authorized_admin(context=context):
            return
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        await send_non_pinging_reply(
            context=context,
            message=format_user_characters_error_message(error=err),
        )
        return

    set_mention_metric_command(context=context, command_key=f"characters.{syntax.action}")
    if syntax.is_admin_action and not await is_authorized_admin(context=context):
        return

    target_user_id: int | None = None
    try:
        command = await resolve_user_characters_mention_command(context=context, syntax=syntax)
        if command.is_admin_action and command.target_member is not None:
            target_user_id = command.target_member.id
        await _dispatch_mention_characters_action(
            bot=bot,
            context=context,
            command=command,
            raw_args=args,
        )
    except AdminPermissionError:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        await send_non_pinging_reply(context=context, message=ADMIN_PERMISSION_ERROR)
    except UserCharactersError as err:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        await send_non_pinging_reply(
            context=context,
            message=format_user_characters_error_message(
                error=err,
                target_user_id=target_user_id,
            ),
        )
    except ClassicRankError as err:
        record_classicrank_error_outcome(
            target=context,
            error=err,
            character_name=syntax.character_name,
            guild_id=context.guild.id if context.guild is not None else None,
        )
        await send_non_pinging_reply(
            context=context,
            message=format_classicrank_error_message(error=err),
        )


async def handle_mention_who(
    *,
    bot: commands.Bot,
    context: commands.Context,
    args: str | None = None,
) -> None:
    """Handles top-level `@grouchibot who [is] <character_name>` mention commands."""
    if not await validate_mention_guild(context=context):
        return

    try:
        character_name = parse_who_character_name(raw_args=args)
        await _send_mention_who_reply(bot=bot, context=context, character_name=character_name)
    except UserCharactersError as err:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        await send_non_pinging_reply(
            context=context,
            message=format_user_characters_error_message(error=err),
        )
