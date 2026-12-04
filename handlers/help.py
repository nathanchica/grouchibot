from discord.ext import commands

from command_docs.help import HELP_COMMAND_DOCS
from handlers.common import mark_mention_command_succeeded, reply_mention_usage


async def handle_help(*, bot: commands.Bot, context: commands.Context) -> None:
    """Replies with the top-level mention command usage embed."""
    sent = await reply_mention_usage(
        bot=bot,
        context=context,
        doc=HELP_COMMAND_DOCS,
    )
    if sent is not None:
        mark_mention_command_succeeded(context=context)
