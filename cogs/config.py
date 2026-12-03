from typing import Final

from discord.ext import commands

from cogs._admin import AdminMentionCog
from services.config.common import ensure_not_self_lockout
from services.config.errors import ConfigError
from utils.documentation import CommandDoc
from utils.interactions import send_non_pinging_reply
from views.config.editor import ConfigEditView
from views.config.formatting import (
    build_config_embed,
    build_reset_prompt_embed,
    format_config_error_message,
)
from views.config.reset import ConfigResetConfirmView

CONFIG_COMMAND_DOCS: Final[CommandDoc] = CommandDoc(
    name="config",
    aliases=("settings",),
    summary="View or configure server settings for this server.",
    children=(
        CommandDoc(
            name="show",
            aliases=("view",),
            summary="Show the current server configuration.",
        ),
        CommandDoc(
            name="edit",
            aliases=("ui",),
            summary="Open an interactive panel to edit server settings.",
        ),
        CommandDoc(
            name="reset",
            summary="Reset all server settings to defaults (with confirmation).",
        ),
    ),
)


class ConfigCog(AdminMentionCog):
    """Mention commands for viewing, editing, and resetting per-server configuration."""

    @commands.group(name="config", aliases=["settings"], invoke_without_command=True, case_insensitive=True)
    async def config_group(self, context: commands.Context) -> None:
        """Displays available per-server configuration subcommands."""
        await self._reply_group_usage(
            context=context,
            doc=CONFIG_COMMAND_DOCS,
            command_path="config",
        )

    @config_group.command(name="show", aliases=["view"])
    async def show_config(self, context: commands.Context) -> None:
        """Displays the server's current configuration."""
        config = await self._authorize_guild_admin_config(context=context)
        if config is None:
            return
        embed = build_config_embed(config=config, guild=context.guild)
        await send_non_pinging_reply(context=context, embed=embed)

    @config_group.command(name="edit", aliases=["ui"])
    async def edit_config(self, context: commands.Context) -> None:
        """Opens an interactive Discord UI panel for configuring server settings."""
        config = await self._authorize_guild_admin_config(context=context)
        if config is None:
            return
        view = ConfigEditView(
            db=self.bot.db,
            author_id=context.author.id,
            config=config,
            guild=context.guild,
            bot=self.bot,
        )
        view.message = await send_non_pinging_reply(
            context=context,
            view=view,
        )

    @config_group.command(name="reset")
    async def reset_config(self, context: commands.Context) -> None:
        """Prompts for confirmation before resetting all server settings to defaults."""
        config = await self._authorize_guild_admin_config(context=context)
        if config is None:
            return

        try:
            ensure_not_self_lockout(user=context.author, proposed_role_ids=[])
        except ConfigError as err:
            await send_non_pinging_reply(
                context=context,
                message=format_config_error_message(error=err),
            )
            return

        view = ConfigResetConfirmView(
            db=self.bot.db,
            author_id=context.author.id,
            config=config,
            guild=context.guild,
        )
        view.message = await send_non_pinging_reply(
            context=context,
            embed=build_reset_prompt_embed(config=config, guild=context.guild),
            view=view,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ConfigCog(bot))
