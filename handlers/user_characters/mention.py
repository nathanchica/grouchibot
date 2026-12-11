import logging

from discord.ext import commands

from command_docs.user_characters import CHARACTERS_COMMAND_DOCS
from data.metrics.constants import MetricOutcome
from handlers.common import (
    authorize_guild_admin_config,
    mark_mention_command_succeeded,
    reply_mention_usage,
    set_command_metric_outcome,
    set_mention_metric_command,
    validate_mention_guild,
)
from handlers.user_characters.common import record_classicrank_error_outcome
from services.classicrank.actions import lookup_classicrank_character
from services.classicrank.errors import ClassicRankError
from services.common import get_embed_color
from services.context import GuildContext
from services.user_characters.actions import (
    load_user_characters,
    prepare_add_user_character,
    remove_user_character,
)
from services.user_characters.errors import UserCharactersError
from services.user_characters.parser import (
    ParsedUserCharactersMentionCommand,
    parse_user_characters_mention_args,
)
from utils.interactions import send_non_pinging_reply
from views.common import ViewContext
from views.user_characters.character_view import CharacterView
from views.user_characters.confirm_view import CharacterRegisterConfirmView
from views.user_characters.formatting import (
    build_user_characters_list_embed,
    format_character_removed_message,
    format_classicrank_error_message,
    format_user_characters_error_message,
)

logger = logging.getLogger(__name__)
_ADMIN_MENTION_ACTIONS = ("admin_add", "admin_remove")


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
        target = command.target_member if command.target_member is not None else context.author
        is_self = target.id == context.author.id
        snapshot = await load_user_characters(
            user=target,
            use_cache=False,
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

    if action == "add":
        if command.character_name is None:
            raise ValueError("character_name is required for mention action 'add'")
        prepared = await prepare_add_user_character(
            user=context.author,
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
        )
        sent = await send_non_pinging_reply(context=context, view=view)
        if sent is None:
            view.stop()
            set_command_metric_outcome(target=context, outcome=MetricOutcome.ERROR)
            return
        view.message = sent
        mark_mention_command_succeeded(context=context)
        return

    if action == "remove":
        if command.character_name is None:
            raise ValueError("character_name is required for mention action 'remove'")
        result = await remove_user_character(
            user=context.author,
            raw_name=command.character_name,
            ctx=ctx,
        )
        mark_mention_command_succeeded(context=context)
        await send_non_pinging_reply(
            context=context,
            message=format_character_removed_message(result=result),
        )
        return

    if action in ("admin_add", "admin_remove"):
        target = command.target_member
        if target is None or command.character_name is None:
            raise ValueError(f"target_member and character_name are required for mention action {action!r}")

        if action == "admin_add":
            prepared = await prepare_add_user_character(
                user=target,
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
            sent = await send_non_pinging_reply(context=context, view=view)
            if sent is None:
                view.stop()
                set_command_metric_outcome(target=context, outcome=MetricOutcome.ERROR)
                return
            view.message = sent
            mark_mention_command_succeeded(context=context)
            return

        result = await remove_user_character(
            user=target,
            raw_name=command.character_name,
            ctx=ctx,
        )
        logger.info(
            "Admin %s removed character %r from user %s in server %s",
            context.author.id,
            result.character.name,
            target.id,
            ctx.guild_id,
        )
        mark_mention_command_succeeded(context=context)
        await send_non_pinging_reply(
            context=context,
            message=format_character_removed_message(result=result, target_user_id=target.id),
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

    parsed = await parse_user_characters_mention_args(context=context, args=args)
    if parsed.resolved_action is not None:
        set_mention_metric_command(context=context, command_key=f"characters.{parsed.resolved_action}")
    if parsed.is_admin and await authorize_guild_admin_config(context=context) is None:
        return
    if not parsed.success or parsed.command is None:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        if parsed.error is not None:
            await send_non_pinging_reply(
                context=context,
                message=format_user_characters_error_message(error=parsed.error),
            )
        return

    try:
        await _dispatch_mention_characters_action(
            bot=bot,
            context=context,
            command=parsed.command,
            raw_args=args,
        )
    except UserCharactersError as err:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        admin_target = parsed.command.target_member if parsed.command.action in _ADMIN_MENTION_ACTIONS else None
        await send_non_pinging_reply(
            context=context,
            message=format_user_characters_error_message(
                error=err,
                target_user_id=admin_target.id if admin_target is not None else None,
            ),
        )
    except ClassicRankError as err:
        record_classicrank_error_outcome(
            target=context,
            error=err,
            character_name=parsed.command.character_name,
            guild_id=context.guild.id if context.guild is not None else None,
        )
        await send_non_pinging_reply(
            context=context,
            message=format_classicrank_error_message(error=err),
        )
