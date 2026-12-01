import logging

import discord
from discord.ext import commands

from db import DEFAULT_EMBED_COLOR, ServerConfig, get_server_config, is_database_error
from utils.checks import requires_db
from utils.constants import ADMIN_PERMISSION_ERROR, CONFIG_LOAD_ERROR, DB_UNAVAILABLE_ERROR, GUILD_ONLY_ERROR
from utils.documentation import CommandDoc, build_command_usage_embed, get_bot_mention_label
from utils.perms import is_server_admin

logger = logging.getLogger(__name__)


@requires_db
class AdminMentionCog(commands.Cog):
    """Shared helper base for admin-only mention command cogs."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def _fetch_server_config(self, *, server_id: str) -> ServerConfig:
        """Loads server configuration; subclasses may override so module-level patches apply."""
        return await get_server_config(db=self.bot.db, server_id=server_id)

    @staticmethod
    async def _reply(
        *,
        context: commands.Context,
        message: str | None = None,
        embed: discord.Embed | None = None,
        view: discord.ui.View | discord.ui.LayoutView | None = None,
    ) -> discord.Message:
        """Replies safely without pinging the caller or expanding user-supplied mentions."""
        kwargs: dict[str, object] = {
            "mention_author": False,
            "allowed_mentions": discord.AllowedMentions.none(),
        }
        if embed is not None:
            kwargs["embed"] = embed
        if view is not None:
            kwargs["view"] = view
        if message is not None:
            return await context.reply(message, **kwargs)
        return await context.reply(**kwargs)

    async def _authorize_guild_admin_config(self, *, context: commands.Context) -> ServerConfig | None:
        """Validates guild context, DB availability, and admin access, returning the ServerConfig or None."""
        if context.guild is None:
            await self._reply(context=context, message=GUILD_ONLY_ERROR)
            return None

        if self.bot.db is None:
            logger.error("%s command rejected in server %s: bot.db is None", self.__class__.__name__, context.guild.id)
            await self._reply(context=context, message=DB_UNAVAILABLE_ERROR)
            return None

        try:
            config = await self._fetch_server_config(server_id=str(context.guild.id))
        except Exception as err:
            if is_database_error(exc=err):
                raise
            logger.exception("Failed to load server config for server %s", context.guild.id)
            await self._reply(context=context, message=CONFIG_LOAD_ERROR)
            return None

        if not is_server_admin(user=context.author, admin_role_ids=config.admin_role_ids):
            await self._reply(context=context, message=ADMIN_PERMISSION_ERROR)
            return None

        return config

    async def _authorize_guild_admin(self, *, context: commands.Context) -> bool:
        """Validates guild context, DB availability, and server admin authorization."""
        return await self._authorize_guild_admin_config(context=context) is not None

    async def _get_embed_color(self, *, context: commands.Context) -> int:
        """Returns the configured embed hex color for the context's server, or the default color."""
        if context.guild is None or self.bot.db is None:
            return DEFAULT_EMBED_COLOR.hex_value
        try:
            config = await self._fetch_server_config(server_id=str(context.guild.id))
            return config.embed_color.hex_value
        except Exception:
            logger.warning(
                "Failed to load server config embed color for server %s; using default",
                context.guild.id,
                exc_info=True,
            )
            return DEFAULT_EMBED_COLOR.hex_value

    async def _reply_group_usage(
        self,
        *,
        context: commands.Context,
        doc: CommandDoc,
        command_path: str,
    ) -> None:
        """Authorizes admin access and replies with a tree-formatted command usage embed."""
        if not await self._authorize_guild_admin(context=context):
            return
        embed = build_command_usage_embed(
            doc=doc,
            bot_label=get_bot_mention_label(bot=self.bot, guild=context.guild),
            command_path=command_path,
            color=await self._get_embed_color(context=context),
        )
        await self._reply(context=context, embed=embed)
