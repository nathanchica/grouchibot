from discord.ext import commands

from command_docs.help import HELP_COMMAND_DOCS
from handlers.common import reply_mention_usage


async def handle_help(*, bot: commands.Bot, context: commands.Context) -> None:
    """Replies with the top-level mention command usage embed."""
    await reply_mention_usage(
        bot=bot,
        context=context,
        doc=HELP_COMMAND_DOCS,
    )
