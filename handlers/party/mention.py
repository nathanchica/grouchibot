from discord.ext import commands

from command_docs.party import PARTY_COMMAND_DOCS
from data.metrics.constants import MetricOutcome
from handlers.common import (
    mark_mention_command_succeeded,
    reply_mention_usage,
    set_command_metric_outcome,
    set_mention_metric_command,
    validate_mention_guild,
)
from services.availability.errors import AvailabilityError
from services.common import get_embed_color
from services.context import GuildContext
from services.party.availability import load_party_availability
from services.party.errors import PartyError
from services.party.members import (
    add_members_to_party,
    demote_leaders_from_party,
    get_party_self_info,
    leave_server_party,
    prepare_party_add,
    prepare_party_join,
    promote_members_to_leaders,
    remove_member_from_party,
)
from services.party.move import move_member_between_parties
from services.party.mutations import prepare_party_delete, prepare_party_edit
from services.party.parser import ParsedPartyMentionCommand, parse_party_mention_args
from services.party.queries import load_party_info_card, load_server_parties_page
from services.party.types import PartyRef
from utils.interactions import send_non_pinging_reply
from views.availability.formatting import format_availability_error_message
from views.common import ViewContext
from views.party.availability_view import PartyAvailabilityView
from views.party.delete_view import PartyDeleteConfirmView
from views.party.formatting import (
    PARTY_PAGE_SIZE,
    build_party_notice_embed,
    format_party_error_message,
    format_party_leaders_demoted_message,
    format_party_leaders_promoted_message,
    format_party_left_message,
    format_party_member_moved_message,
    format_party_member_removed_message,
    format_party_members_added_message,
    format_party_role_warnings,
)
from views.party.info_view import PartyInfoView
from views.party.launcher_view import PartyLauncherView
from views.party.list_view import PartyListView
from views.party.self_view import PartySelfView


async def _send_party_view_reply(
    *,
    context: commands.Context,
    view: (
        PartyLauncherView
        | PartyListView
        | PartyInfoView
        | PartyAvailabilityView
        | PartySelfView
        | PartyDeleteConfirmView
    ),
) -> None:
    """Sends a party LayoutView reply and marks the mention command succeeded if delivered."""
    view.message = await send_non_pinging_reply(context=context, view=view)
    if view.message is not None:
        mark_mention_command_succeeded(context=context)


def _require_command_alias(*, command: ParsedPartyMentionCommand) -> PartyRef:
    if command.alias is None:
        raise ValueError(f"Party alias is required for mention action {command.action!r}")
    return PartyRef.by_alias(command.alias)


async def _dispatch_mention_party_view_or_action(
    *,
    bot: commands.Bot,
    context: commands.Context,
    command: ParsedPartyMentionCommand,
    raw_args: str | None,
) -> None:
    """Executes a validated `@bot party ...` action and replies in-channel."""
    action = command.action

    if action == "help":
        sent = await reply_mention_usage(
            bot=bot,
            context=context,
            doc=PARTY_COMMAND_DOCS,
            command_path="party",
        )
        if raw_args is not None and bool(raw_args.strip()) and sent is not None:
            mark_mention_command_succeeded(context=context)
        return

    ctx = GuildContext.from_command(context=context, bot=bot)

    if action == "create":
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
        view_ctx = ViewContext.from_command(context=context, bot=bot, embed_color=embed_color)
        view = PartyLauncherView.for_create(view_ctx=view_ctx)
        await _send_party_view_reply(context=context, view=view)
        return

    if action == "list":
        data = await load_server_parties_page(
            ctx=ctx,
            page=0,
            page_size=PARTY_PAGE_SIZE,
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
        view_ctx = ViewContext.from_command(context=context, bot=bot, embed_color=embed_color)
        view = PartyListView(view_ctx=view_ctx, list_page=data.page)
        await _send_party_view_reply(context=context, view=view)
        return

    if action == "view":
        data = await load_party_info_card(
            ctx=ctx,
            party=_require_command_alias(command=command),
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
        view_ctx = ViewContext.from_command(context=context, bot=bot, embed_color=embed_color)
        view = PartyInfoView(
            view_ctx=view_ctx,
            summary=data.summary,
            display_names=data.display_names,
        )
        await _send_party_view_reply(context=context, view=view)
        warning_text = format_party_role_warnings(warnings=data.role_warnings)
        if warning_text is not None:
            warning_embed = build_party_notice_embed(description=warning_text, embed_color=embed_color)
            await send_non_pinging_reply(context=context, embed=warning_embed)
        return

    if action == "join":
        join_ctx = await prepare_party_join(
            ctx=ctx,
            actor=context.author,
            party=_require_command_alias(command=command),
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
        view_ctx = ViewContext.from_command(context=context, bot=bot, embed_color=embed_color)
        view = PartyLauncherView.for_join(
            view_ctx=view_ctx,
            party=join_ctx.party,
        )
        await _send_party_view_reply(context=context, view=view)
        return

    if action == "leave":
        result = await leave_server_party(
            ctx=ctx,
            actor=context.author,
            party=_require_command_alias(command=command),
        )
        mark_mention_command_succeeded(context=context)
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
        embed = build_party_notice_embed(
            description=format_party_left_message(result=result, actor_id=context.author.id),
            embed_color=embed_color,
        )
        await send_non_pinging_reply(context=context, embed=embed)
        return

    if action == "self":
        self_info = await get_party_self_info(
            ctx=ctx,
            actor=context.author,
            party=_require_command_alias(command=command),
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
        view_ctx = ViewContext.from_command(context=context, bot=bot, embed_color=embed_color)
        view = PartySelfView(
            view_ctx=view_ctx,
            self_info=self_info,
            user=context.author,
            is_ephemeral=False,
        )
        await _send_party_view_reply(context=context, view=view)
        return

    if action == "availability":
        result = await load_party_availability(
            ctx=ctx,
            requester=context.author,
            party=_require_command_alias(command=command),
            raw_when=command.raw_when,
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
        view_ctx = ViewContext.from_command(context=context, bot=bot, embed_color=embed_color)
        view = PartyAvailabilityView(
            view_ctx=view_ctx,
            result=result,
        )
        await _send_party_view_reply(context=context, view=view)
        warning_text = format_party_role_warnings(warnings=result.role_warnings)
        if warning_text is not None:
            warning_embed = build_party_notice_embed(description=warning_text, embed_color=embed_color)
            await send_non_pinging_reply(context=context, embed=warning_embed)
        return

    if action == "add":
        if not command.targets:
            add_ctx = await prepare_party_add(
                ctx=ctx,
                actor=context.author,
                party=_require_command_alias(command=command),
            )
            embed_color = await get_embed_color(guild_id=ctx.guild_id)
            view_ctx = ViewContext.from_command(context=context, bot=bot, embed_color=embed_color)
            view = PartyLauncherView.for_add(
                view_ctx=view_ctx,
                party=add_ctx.party,
            )
            await _send_party_view_reply(context=context, view=view)
            return

        outcome = await add_members_to_party(
            ctx=ctx,
            actor=context.author,
            party=_require_command_alias(command=command),
            targets=command.targets,
        )
        if outcome.added_user_ids:
            mark_mention_command_succeeded(context=context)
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
        embed = build_party_notice_embed(
            description=format_party_members_added_message(outcome=outcome),
            embed_color=embed_color,
        )
        sent = await send_non_pinging_reply(context=context, embed=embed)
        if not outcome.added_user_ids and sent is not None:
            mark_mention_command_succeeded(context=context)
        return

    if action == "remove":
        if command.target_user_id is None:
            raise ValueError("Target user ID is required for mention action 'remove'")
        result = await remove_member_from_party(
            ctx=ctx,
            actor=context.author,
            party=_require_command_alias(command=command),
            target=command.target_user_id,
        )
        mark_mention_command_succeeded(context=context)
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
        embed = build_party_notice_embed(
            description=format_party_member_removed_message(result=result),
            embed_color=embed_color,
        )
        await send_non_pinging_reply(context=context, embed=embed)
        return

    if action == "move":
        if command.from_alias is None or command.to_alias is None or not command.targets:
            raise ValueError("from_alias, to_alias, and target are required for mention action 'move'")
        outcome = await move_member_between_parties(
            ctx=ctx,
            actor=context.author,
            from_party=PartyRef.by_alias(command.from_alias),
            to_party=PartyRef.by_alias(command.to_alias),
            target=command.targets[0],
        )
        changed = outcome.removed_from_source or outcome.added_to_destination
        if changed:
            mark_mention_command_succeeded(context=context)
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
        embed = build_party_notice_embed(
            description=format_party_member_moved_message(outcome=outcome),
            embed_color=embed_color,
        )
        sent = await send_non_pinging_reply(context=context, embed=embed)
        if not changed and sent is not None:
            mark_mention_command_succeeded(context=context)
        return

    if action == "edit":
        edit_ctx = await prepare_party_edit(
            ctx=ctx,
            actor=context.author,
            party=_require_command_alias(command=command),
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
        view_ctx = ViewContext.from_command(context=context, bot=bot, embed_color=embed_color)
        view = PartyLauncherView.for_edit(
            view_ctx=view_ctx,
            party=edit_ctx.party,
        )
        await _send_party_view_reply(context=context, view=view)
        return

    if action == "promote":
        outcome = await promote_members_to_leaders(
            ctx=ctx,
            actor=context.author,
            party=_require_command_alias(command=command),
            targets=command.targets,
        )
        if outcome.promoted_user_ids:
            mark_mention_command_succeeded(context=context)
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
        embed = build_party_notice_embed(
            description=format_party_leaders_promoted_message(outcome=outcome),
            embed_color=embed_color,
        )
        sent = await send_non_pinging_reply(context=context, embed=embed)
        if not outcome.promoted_user_ids and sent is not None:
            mark_mention_command_succeeded(context=context)
        return

    if action == "demote":
        outcome = await demote_leaders_from_party(
            ctx=ctx,
            actor=context.author,
            party=_require_command_alias(command=command),
            targets=command.target_user_ids,
        )
        if outcome.demoted_user_ids:
            mark_mention_command_succeeded(context=context)
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
        embed = build_party_notice_embed(
            description=format_party_leaders_demoted_message(outcome=outcome),
            embed_color=embed_color,
        )
        sent = await send_non_pinging_reply(context=context, embed=embed)
        if not outcome.demoted_user_ids and sent is not None:
            mark_mention_command_succeeded(context=context)
        return

    if action == "delete":
        delete_ctx = await prepare_party_delete(
            ctx=ctx,
            actor=context.author,
            party=_require_command_alias(command=command),
        )
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
        view_ctx = ViewContext.from_command(context=context, bot=bot, embed_color=embed_color)
        view = PartyDeleteConfirmView(
            view_ctx=view_ctx,
            party=delete_ctx.party,
            is_ephemeral=False,
        )
        await _send_party_view_reply(context=context, view=view)
        return

    raise ValueError(f"Unsupported party mention action: {action!r}")


async def handle_mention_party(
    *,
    bot: commands.Bot,
    context: commands.Context,
    args: str | None = None,
) -> None:
    """Handles `@grouchibot party ...` mention commands for creating and managing parties."""
    if not await validate_mention_guild(context=context):
        return

    parsed = await parse_party_mention_args(context=context, args=args)
    if parsed.resolved_action is not None:
        set_mention_metric_command(context=context, command_key=f"party.{parsed.resolved_action}")
    if not parsed.success or parsed.command is None:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        if parsed.error is not None:
            await send_non_pinging_reply(
                context=context,
                message=format_party_error_message(error=parsed.error),
            )
        return

    try:
        await _dispatch_mention_party_view_or_action(
            bot=bot,
            context=context,
            command=parsed.command,
            raw_args=args,
        )
    except PartyError as err:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        await send_non_pinging_reply(
            context=context,
            message=format_party_error_message(error=err),
        )
    except AvailabilityError as err:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        await send_non_pinging_reply(
            context=context,
            message=format_availability_error_message(error=err),
        )
