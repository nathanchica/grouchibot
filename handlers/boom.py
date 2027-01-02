from discord.ext import commands

from data.metrics.constants import MetricOutcome
from handlers.common import (
    mark_mention_command_succeeded,
    set_command_metric_outcome,
    validate_mention_guild,
)
from utils.interactions import send_non_pinging_reply
from utils.mentions import UserMentionParseError, extract_user_mentions
from utils.user import resolve_guild_member_by_id
from views.boom import (
    BOOM_RENDER_ERROR,
    build_boom_avatar_file,
    format_boom_member_not_found,
    format_boom_parse_error,
)


async def handle_boom(*, context: commands.Context, args: str | None = None) -> None:
    """Handles `@bot boom @user` by replying with the target's avatar under the destroyed overlay."""
    if not await validate_mention_guild(context=context):
        return

    # Require exactly one explicit user mention with no extra trailing text.
    try:
        extracted = extract_user_mentions(
            text=args,
            max_targets=1,
            allow_trailing=False,
        )
    except UserMentionParseError as err:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        await send_non_pinging_reply(
            context=context,
            message=format_boom_parse_error(reason=err.reason),
        )
        return

    # Resolve the guild member so per-server avatars are picked up when available.
    target_id = extracted.user_ids[0]
    member = await resolve_guild_member_by_id(context=context, user_id=target_id)
    if member is None:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        await send_non_pinging_reply(
            context=context,
            message=format_boom_member_not_found(user_id=target_id),
        )
        return

    boom_file = await build_boom_avatar_file(member=member)
    if boom_file is None:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.ERROR)
        await send_non_pinging_reply(
            context=context,
            message=BOOM_RENDER_ERROR,
        )
        return

    sent = await send_non_pinging_reply(context=context, file=boom_file)
    if sent is None:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.ERROR)
        return
    mark_mention_command_succeeded(context=context)
