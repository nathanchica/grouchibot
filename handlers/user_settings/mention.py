from discord.ext import commands

from data.metrics.constants import MetricOutcome
from handlers.common import (
    mark_mention_command_succeeded,
    set_command_metric_outcome,
    validate_mention_guild,
)
from utils.interactions import send_non_pinging_reply
from views.user_settings.formatting import format_mention_settings_redirect_message


async def handle_mention_settings(*, context: commands.Context) -> None:
    """Directs mention callers to use `/settings` slash commands for personal settings."""
    if not await validate_mention_guild(context=context):
        return

    sent = await send_non_pinging_reply(
        context=context,
        message=format_mention_settings_redirect_message(),
    )
    if sent is None:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.ERROR)
        return
    mark_mention_command_succeeded(context=context)
