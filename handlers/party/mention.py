from discord.ext import commands

from command_docs.party import PARTY_COMMAND_DOCS
from handlers.common import (
    mark_mention_command_succeeded,
    reply_mention_usage,
    validate_mention_guild,
)
from handlers.party.common import send_mention_announcement_chunks
from services.common import get_embed_color
from services.party.actions import (
    add_members_to_party,
    demote_leaders_from_party,
    get_party_self_info,
    leave_server_party,
    load_party_info_card,
    load_server_parties_page,
    prepare_party_announce,
    prepare_party_delete,
    prepare_party_edit,
    prepare_party_join,
    promote_members_to_leaders,
    remove_member_from_party,
)
from services.party.errors import PartyServiceError
from services.party.parser import ParsedPartyMentionCommand, parse_party_mention_args
from utils.interactions import send_non_pinging_reply
from views.party.delete_view import PartyDeleteConfirmView
from views.party.formatting import (
    PARTY_PAGE_SIZE,
    build_party_announcement_chunks,
    build_party_notice_embed,
    format_party_error_message,
    format_party_leaders_demoted_message,
    format_party_leaders_promoted_message,
    format_party_left_message,
    format_party_member_removed_message,
    format_party_members_added_message,
)
from views.party.info_view import PartyInfoView
from views.party.launcher_view import PartyLauncherView
from views.party.list_view import PartyListView
from views.party.self_view import PartySelfView


async def _send_party_view_reply(
    *,
    context: commands.Context,
    view: PartyLauncherView | PartyListView | PartyInfoView | PartySelfView | PartyDeleteConfirmView,
) -> None:
    """Sends a party LayoutView reply and marks the mention command succeeded if delivered."""
    view.message = await send_non_pinging_reply(context=context, view=view)
    if view.message is not None:
        mark_mention_command_succeeded(context=context)


async def _dispatch_mention_party_view_or_action(
    *,
    bot: commands.Bot,
    context: commands.Context,
    command: ParsedPartyMentionCommand,
    raw_args: str | None,
) -> None:
    """Executes a validated `@bot party ...` action and replies in-channel."""
    guild = context.guild
    db = bot.db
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

    if action == "create":
        embed_color = await get_embed_color(db=db, guild_id=guild.id)
        view = PartyLauncherView.for_create(
            db=db,
            author_id=context.author.id,
            embed_color=embed_color,
            guild=guild,
            bot=bot,
        )
        await _send_party_view_reply(context=context, view=view)
        return

    if action == "list":
        data = await load_server_parties_page(
            db=db,
            guild_id=guild.id,
            page=0,
            page_size=PARTY_PAGE_SIZE,
        )
        embed_color = await get_embed_color(db=db, guild_id=guild.id)
        view = PartyListView(
            db=db,
            author_id=context.author.id,
            list_page=data.page,
            embed_color=embed_color,
            guild=guild,
        )
        if data.page.total_pages <= 1:
            view.stop()
        await _send_party_view_reply(context=context, view=view)
        return

    if action == "view":
        data = await load_party_info_card(
            db=db,
            guild_id=guild.id,
            alias=command.alias,
            guild=guild,
            bot=bot,
        )
        embed_color = await get_embed_color(db=db, guild_id=guild.id)
        view = PartyInfoView(
            db=db,
            author_id=context.author.id,
            summary=data.summary,
            display_names=data.display_names,
            embed_color=embed_color,
            guild=guild,
            bot=bot,
        )
        await _send_party_view_reply(context=context, view=view)
        return

    if action == "join":
        join_ctx = await prepare_party_join(
            db=db,
            guild_id=guild.id,
            actor=context.author,
            alias=command.alias,
        )
        embed_color = await get_embed_color(db=db, guild_id=guild.id)
        view = PartyLauncherView.for_join(
            db=db,
            author_id=context.author.id,
            party=join_ctx.party,
            embed_color=embed_color,
            guild=guild,
            bot=bot,
        )
        await _send_party_view_reply(context=context, view=view)
        return

    if action == "leave":
        result = await leave_server_party(
            db=db,
            guild_id=guild.id,
            actor_id=context.author.id,
            alias=command.alias,
        )
        mark_mention_command_succeeded(context=context)
        embed_color = await get_embed_color(db=db, guild_id=guild.id)
        embed = build_party_notice_embed(
            description=format_party_left_message(result=result, actor_id=context.author.id),
            embed_color=embed_color,
        )
        await send_non_pinging_reply(context=context, embed=embed)
        return

    if action == "self":
        self_info = await get_party_self_info(
            db=db,
            guild_id=guild.id,
            actor_id=context.author.id,
            alias=command.alias,
        )
        embed_color = await get_embed_color(db=db, guild_id=guild.id)
        view = PartySelfView(
            db=db,
            author_id=context.author.id,
            self_info=self_info,
            user=context.author,
            embed_color=embed_color,
            is_ephemeral=False,
        )
        await _send_party_view_reply(context=context, view=view)
        return

    if action == "add":
        outcome = await add_members_to_party(
            db=db,
            guild_id=guild.id,
            actor=context.author,
            targets=command.targets,
            alias=command.alias,
        )
        if outcome.added_user_ids:
            mark_mention_command_succeeded(context=context)
        embed_color = await get_embed_color(db=db, guild_id=guild.id)
        embed = build_party_notice_embed(
            description=format_party_members_added_message(outcome=outcome),
            embed_color=embed_color,
        )
        sent = await send_non_pinging_reply(context=context, embed=embed)
        if not outcome.added_user_ids and sent is not None:
            mark_mention_command_succeeded(context=context)
        return

    if action == "remove":
        result = await remove_member_from_party(
            db=db,
            guild_id=guild.id,
            actor=context.author,
            target_user_id=command.target_user_id,
            alias=command.alias,
        )
        mark_mention_command_succeeded(context=context)
        embed_color = await get_embed_color(db=db, guild_id=guild.id)
        embed = build_party_notice_embed(
            description=format_party_member_removed_message(result=result),
            embed_color=embed_color,
        )
        await send_non_pinging_reply(context=context, embed=embed)
        return

    if action == "edit":
        edit_ctx = await prepare_party_edit(
            db=db,
            guild_id=guild.id,
            actor=context.author,
            alias=command.alias,
        )
        embed_color = await get_embed_color(db=db, guild_id=guild.id)
        view = PartyLauncherView.for_edit(
            db=db,
            author_id=context.author.id,
            party=edit_ctx.party,
            embed_color=embed_color,
            guild=guild,
            bot=bot,
        )
        await _send_party_view_reply(context=context, view=view)
        return

    if action == "promote":
        outcome = await promote_members_to_leaders(
            db=db,
            guild_id=guild.id,
            actor=context.author,
            targets=command.targets,
            alias=command.alias,
        )
        if outcome.promoted_user_ids:
            mark_mention_command_succeeded(context=context)
        embed_color = await get_embed_color(db=db, guild_id=guild.id)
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
            db=db,
            guild_id=guild.id,
            actor=context.author,
            target_user_ids=command.target_user_ids,
            alias=command.alias,
        )
        if outcome.demoted_user_ids:
            mark_mention_command_succeeded(context=context)
        embed_color = await get_embed_color(db=db, guild_id=guild.id)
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
            db=db,
            guild_id=guild.id,
            actor=context.author,
            alias=command.alias,
        )
        embed_color = await get_embed_color(db=db, guild_id=guild.id)
        view = PartyDeleteConfirmView(
            db=db,
            author_id=context.author.id,
            party=delete_ctx.party,
            embed_color=embed_color,
            is_ephemeral=False,
        )
        await _send_party_view_reply(context=context, view=view)
        return

    if action == "announce":
        role_mentions = getattr(getattr(context, "message", None), "role_mentions", ()) or ()
        result = await prepare_party_announce(
            db=db,
            guild_id=guild.id,
            actor_id=context.author.id,
            alias=command.alias or "",
            message=command.announcement,
            guild=guild,
            role_mentions=role_mentions,
        )
        chunks = build_party_announcement_chunks(
            alias=result.party.alias,
            actor_id=result.actor_id,
            message=result.message,
            member_user_ids=result.member_user_ids,
        )
        delivered = await send_mention_announcement_chunks(context=context, chunks=chunks)
        if delivered:
            mark_mention_command_succeeded(context=context)
        return

    raise ValueError(f"Unsupported party mention action: {action!r}")


async def handle_mention_party(
    *,
    bot: commands.Bot,
    context: commands.Context,
    args: str | None = None,
) -> None:
    """Handles `@grouchibot party ...` mention commands for creating, managing, and announcing parties."""
    if not await validate_mention_guild(context=context):
        return

    parsed = await parse_party_mention_args(context=context, args=args)
    if not parsed.success or parsed.command is None:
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
    except PartyServiceError as err:
        await send_non_pinging_reply(
            context=context,
            message=format_party_error_message(error=err),
        )
