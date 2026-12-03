import logging

from discord.ext import commands

from db.errors import is_database_error
from db.models import ServerConfig
from services.common import authorize_server_admin
from services.errors import AdminPermissionError
from utils.constants import ADMIN_PERMISSION_ERROR, CONFIG_LOAD_ERROR, GUILD_ONLY_ERROR
from utils.documentation import CommandDoc, build_command_usage_embed, get_bot_mention_label
from utils.interactions import send_non_pinging_reply

logger = logging.getLogger(__name__)


class AdminMentionCog(commands.Cog):
    """Shared helper base for admin-only mention command cogs."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def _authorize_guild_admin_config(self, *, context: commands.Context) -> ServerConfig | None:
        """Validates guild context and admin access, returning the ServerConfig or None."""
        if context.guild is None:
            await send_non_pinging_reply(context=context, message=GUILD_ONLY_ERROR)
            return None

        try:
            return await authorize_server_admin(
                db=self.bot.db,
                guild_id=context.guild.id,
                user=context.author,
            )
        except AdminPermissionError:
            await send_non_pinging_reply(context=context, message=ADMIN_PERMISSION_ERROR)
            return None
        except Exception as err:
            if is_database_error(exc=err):
                raise
            logger.exception("Failed to load server config for server %s", context.guild.id)
            await send_non_pinging_reply(context=context, message=CONFIG_LOAD_ERROR)
            return None

    async def _is_authorized_admin(self, *, context: commands.Context) -> bool:
        """Validates guild context and server admin authorization."""
        return await self._authorize_guild_admin_config(context=context) is not None

    async def _reply_group_usage(
        self,
        *,
        context: commands.Context,
        doc: CommandDoc,
        command_path: str,
    ) -> None:
        """Authorizes admin access and replies with a tree-formatted command usage embed."""
        config = await self._authorize_guild_admin_config(context=context)
        if config is None:
            return
        embed = build_command_usage_embed(
            doc=doc,
            bot_label=get_bot_mention_label(bot=self.bot, guild=context.guild),
            command_path=command_path,
            color=config.embed_color.hex_value,
        )
        await send_non_pinging_reply(context=context, embed=embed)
