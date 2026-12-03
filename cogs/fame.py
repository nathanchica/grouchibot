import logging
from typing import Final

import discord
from discord import app_commands
from discord.ext import commands

from db.constants import FameSource
from services.common import get_embed_color
from services.errors import AdminPermissionError
from services.fame.actions import adjust_user_fame, set_user_fame_as_admin
from services.fame.common import get_user_fame_summary, validate_fame_message, validate_fame_target
from services.fame.errors import FameError
from services.fame.mentions import (
    execute_mention_fame,
    execute_mention_fame_board,
    execute_mention_fame_check,
)
from services.fame.parser import MAX_FAME_TARGETS, FameAction
from services.fame.reactions import process_reaction_fame
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR, GUILD_ONLY_ERROR, MAX_FAME_MESSAGE_LENGTH
from utils.documentation import CommandDoc, build_command_usage_embed, get_bot_mention_label
from utils.interactions import send_non_pinging_reply
from utils.lock import KeyedAsyncLock
from views.fame.board_view import FameBoardView
from views.fame.card import FameActionView, GiveFameButton
from views.fame.formatting import (
    FAME_BOARD_PAGE_SIZE,
    build_fame_action_embed,
    build_fame_board_embed,
    build_fame_board_table_embed,
    build_fame_check_embed,
    format_fame_error_message,
)

logger = logging.getLogger(__name__)

FAME_COMMAND_DOCS: Final[CommandDoc] = CommandDoc(
    name="fame",
    summary="Give +1 fame to mentioned users, check a user's fame level, or view the fame board.",
    children=(
        CommandDoc(
            name="@user... [message]",
            summary=(
                f"Raise fame by 1 for up to {MAX_FAME_TARGETS} mentioned users "
                f"(optional message up to {MAX_FAME_MESSAGE_LENGTH} chars). "
                "Mention yourself alongside others to include yourself in the 24-hour Give fame button."
            ),
        ),
        CommandDoc(
            name="check",
            args="@user",
            summary="Check a mentioned user's fame level.",
        ),
        CommandDoc(
            name="board",
            summary="View the server's fame board and 7-day changes.",
        ),
    ),
)

DEFAME_COMMAND_DOCS: Final[CommandDoc] = CommandDoc(
    name="defame",
    summary="Drop fame by 1 for one or more mentioned users, with an optional message.",
    children=(
        CommandDoc(
            name="@user... [message]",
            summary=(
                f"Drop fame by 1 for up to {MAX_FAME_TARGETS} mentioned users "
                f"(optional message up to {MAX_FAME_MESSAGE_LENGTH} chars)."
            ),
        ),
    ),
)


@app_commands.guild_only()
class FameCog(commands.GroupCog, group_name="fame", group_description="Fame related commands"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._mention_locks: KeyedAsyncLock[tuple[str, str]] = KeyedAsyncLock()

    async def cog_load(self) -> None:
        """Registers persistent fame UI components when the cog loads."""
        self.bot.add_dynamic_items(GiveFameButton)

    async def _validate_guild(self, interaction: discord.Interaction) -> bool:
        """Validates that the interaction occurred within a server."""
        if not interaction.guild:
            await interaction.response.send_message(
                GUILD_ONLY_ERROR,
                ephemeral=True,
            )
            return False
        return True

    async def _validate_target(
        self,
        *,
        interaction: discord.Interaction,
        user: discord.Member,
        allow_self: bool = False,
        action: str = "raise",
    ) -> bool:
        """Validates interaction guild, target member, and self-action permissions."""
        if not await self._validate_guild(interaction):
            return False

        try:
            validate_fame_target(
                actor_id=interaction.user.id,
                target_id=user.id,
                target_is_bot=user.bot,
                allow_self=allow_self,
                action=action,
            )
        except FameError as err:
            await interaction.response.send_message(
                format_fame_error_message(error=err),
                ephemeral=True,
            )
            return False

        return True

    async def _send_ephemeral_followup_error(self, interaction: discord.Interaction, message: str) -> None:
        """Deletes the deferred public thinking placeholder and sends an ephemeral error followup."""
        try:
            await interaction.delete_original_response()
        except discord.NotFound:
            pass
        except discord.HTTPException as err:
            logger.warning(
                "Failed to delete deferred response (status=%s); skipping followup to keep error private",
                err.status,
            )
            return
        await interaction.followup.send(message, ephemeral=True)

    async def _adjust_fame(
        self,
        *,
        interaction: discord.Interaction,
        user: discord.Member,
        delta: int,
        action: str,
        action_past: str,
        source: FameSource,
        message: str | None = None,
    ) -> None:
        """Handles standard single-target slash fame adjustments (+1 raise, -1 drop)."""
        if not await self._validate_target(interaction=interaction, user=user, allow_self=False, action=action):
            return

        try:
            normalized_message = validate_fame_message(
                message=message,
                max_length=MAX_FAME_MESSAGE_LENGTH,
            )
        except FameError as err:
            await interaction.response.send_message(
                format_fame_error_message(error=err),
                ephemeral=True,
            )
            return

        await interaction.response.defer()
        try:
            result = await adjust_user_fame(
                db=self.bot.db,
                guild_id=interaction.guild.id,
                actor_id=interaction.user.id,
                target_id=user.id,
                delta=delta,
                action=action,
                source=source,
            )
        except FameError as err:
            await self._send_ephemeral_followup_error(interaction, format_fame_error_message(error=err))
            return
        except Exception:
            logger.exception("Failed to %s fame for user %s", action_past, user.id)
            await self._send_ephemeral_followup_error(interaction, GENERIC_ERROR)
            return

        view = FameActionView(
            db=self.bot.db,
            actor=interaction.user,
            targets=[user],
            action=action,
            action_past=action_past,
            delta=delta,
            card_id=result.card_id,
            message=normalized_message,
            embed_color=result.embed_color,
        )
        allowed_mentions = discord.AllowedMentions(
            everyone=False,
            roles=False,
            users=[interaction.user, user],
        )
        view.message = await interaction.followup.send(view=view, allowed_mentions=allowed_mentions)

    @app_commands.command(name="raise", description="Raise a user's fame level by 1")
    @app_commands.describe(
        user="The server member to give fame to",
        message=f"Optional message to include (max {MAX_FAME_MESSAGE_LENGTH} characters)",
    )
    async def raise_fame(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        *,
        message: app_commands.Range[str, 1, MAX_FAME_MESSAGE_LENGTH] | None = None,
    ) -> None:
        """Increments the target user's fame level by 1."""
        await self._adjust_fame(
            interaction=interaction,
            user=user,
            delta=1,
            action="raise",
            action_past="raised",
            source=FameSource.FAME_RAISE_COMMAND,
            message=message,
        )

    @app_commands.command(name="drop", description="Decrease a user's fame level by 1")
    @app_commands.describe(
        user="The server member to drop fame for",
        message=f"Optional message to include (max {MAX_FAME_MESSAGE_LENGTH} characters)",
    )
    async def drop_fame(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        *,
        message: app_commands.Range[str, 1, MAX_FAME_MESSAGE_LENGTH] | None = None,
    ) -> None:
        """Decrements the target user's fame level by 1."""
        await self._adjust_fame(
            interaction=interaction,
            user=user,
            delta=-1,
            action="drop",
            action_past="dropped",
            source=FameSource.FAME_DROP_COMMAND,
            message=message,
        )

    @app_commands.command(name="set", description="(Admin only) Set a user's fame level to a specified value")
    @app_commands.describe(user="The server member to set fame for", value="The fame level to set")
    async def set_fame(self, interaction: discord.Interaction, *, user: discord.Member, value: int) -> None:
        """Overwrites the target user's fame level to a specified value."""
        if not await self._validate_target(interaction=interaction, user=user, allow_self=True, action="set"):
            return

        await interaction.response.defer()
        try:
            result = await set_user_fame_as_admin(
                db=self.bot.db,
                guild_id=interaction.guild.id,
                actor=interaction.user,
                target_id=user.id,
                new_fame=value,
            )
        except AdminPermissionError:
            await self._send_ephemeral_followup_error(interaction, ADMIN_PERMISSION_ERROR)
            return
        except FameError as err:
            await self._send_ephemeral_followup_error(interaction, format_fame_error_message(error=err))
            return
        except Exception:
            logger.exception("Failed to set fame for user %s", user.id)
            await self._send_ephemeral_followup_error(interaction, GENERIC_ERROR)
            return

        embed = build_fame_action_embed(
            actor=interaction.user,
            target=user,
            action_past="set",
            new_total=result.new_total,
            embed_color=result.embed_color,
        )
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="check", description="Check a user's fame level")
    @app_commands.describe(user="The server member to check (defaults to yourself)")
    async def check_fame(
        self,
        interaction: discord.Interaction,
        user: discord.Member | None = None,
    ) -> None:
        """Displays the fame level of a server member."""
        if not await self._validate_guild(interaction):
            return

        target = user or interaction.user
        summary = await get_user_fame_summary(
            db=self.bot.db,
            guild_id=interaction.guild.id,
            user_id=target.id,
        )
        embed = build_fame_check_embed(
            target=target,
            total_fame=summary.total_fame,
            embed_color=summary.embed_color,
        )
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="board", description="Fame report")
    async def board(self, interaction: discord.Interaction) -> None:
        """Placeholder for the fame board command."""
        guild_id = interaction.guild.id if interaction.guild is not None else None
        embed_color = await get_embed_color(db=self.bot.db, guild_id=guild_id)
        embed = build_fame_board_embed(embed_color=embed_color)
        await interaction.response.send_message(embed=embed)

    async def _reply_mention_usage(
        self,
        *,
        context: commands.Context,
        doc: CommandDoc,
        command_path: str,
    ) -> None:
        """Replies with the usage embed for a fame/defame mention command."""
        color = await get_embed_color(
            db=self.bot.db,
            guild_id=context.guild.id if context.guild is not None else None,
        )
        embed = build_command_usage_embed(
            doc=doc,
            bot_label=get_bot_mention_label(bot=self.bot, guild=context.guild),
            command_path=command_path,
            color=color,
        )
        await send_non_pinging_reply(context=context, embed=embed)

    async def _handle_fame_mention(
        self,
        *,
        context: commands.Context,
        args: str | None,
        action: FameAction,
        action_past: str,
        delta: int,
        source: FameSource,
        doc: CommandDoc,
        command_path: str,
    ) -> None:
        """Processes `@bot fame` and `@bot defame` mention commands for 1-50 targets."""
        if context.guild is None:
            await send_non_pinging_reply(context=context, message=GUILD_ONLY_ERROR)
            return

        outcome = await execute_mention_fame(
            db=self.bot.db,
            mention_locks=self._mention_locks,
            context=context,
            args=args,
            action=action,
            delta=delta,
            source=source,
        )

        if outcome.status == "already_executed":
            return
        if outcome.status == "show_usage":
            await self._reply_mention_usage(context=context, doc=doc, command_path=command_path)
            return
        if outcome.status == "rejected" and outcome.error is not None:
            await send_non_pinging_reply(
                context=context,
                message=format_fame_error_message(error=outcome.error),
            )
            return
        if outcome.status != "success" or outcome.parsed is None or outcome.embed_color is None:
            await send_non_pinging_reply(context=context, message=GENERIC_ERROR)
            return

        view = FameActionView(
            db=self.bot.db,
            actor=context.author,
            targets=outcome.parsed.targets,
            action=action,
            action_past=action_past,
            delta=delta,
            include_actor=outcome.parsed.include_actor,
            card_id=outcome.card_id,
            avatar_filename=outcome.avatar_file.filename if outcome.avatar_file is not None else None,
            message=outcome.parsed.message,
            embed_color=outcome.embed_color,
        )
        view.message = await send_non_pinging_reply(
            context=context,
            view=view,
            file=outcome.avatar_file,
        )

    @commands.group(name="fame", invoke_without_command=True, case_insensitive=True)
    async def fame_group(self, context: commands.Context, *, args: str | None = None) -> None:
        """Gives +1 fame to one or more mentioned users, or shows usage without arguments."""
        await self._handle_fame_mention(
            context=context,
            args=args,
            action="raise",
            action_past="raised",
            delta=1,
            source=FameSource.FAME_MENTION_COMMAND,
            doc=FAME_COMMAND_DOCS,
            command_path="fame",
        )

    @fame_group.command(name="check")
    async def check_fame_mention(self, context: commands.Context, *, args: str | None = None) -> None:
        """Displays the fame profile of a mentioned server member."""
        if context.guild is None:
            await send_non_pinging_reply(context=context, message=GUILD_ONLY_ERROR)
            return

        outcome = await execute_mention_fame_check(
            db=self.bot.db,
            context=context,
            args=args,
        )
        if outcome.status == "rejected" and outcome.error is not None:
            await send_non_pinging_reply(
                context=context,
                message=format_fame_error_message(error=outcome.error),
            )
            return
        if outcome.status != "success" or outcome.target is None or outcome.summary is None:
            await send_non_pinging_reply(context=context, message=GENERIC_ERROR)
            return

        embed = build_fame_check_embed(
            target=outcome.target,
            total_fame=outcome.summary.total_fame,
            embed_color=outcome.summary.embed_color,
        )
        await send_non_pinging_reply(context=context, embed=embed)

    @fame_group.command(name="board")
    async def board_fame_mention(self, context: commands.Context, *, extra: str | None = None) -> None:
        """Displays the server's fame board ordered by fame descending with 7-day deltas."""
        if context.guild is None:
            await send_non_pinging_reply(context=context, message=GUILD_ONLY_ERROR)
            return

        outcome = await execute_mention_fame_board(
            db=self.bot.db,
            context=context,
            extra=extra,
            page_size=FAME_BOARD_PAGE_SIZE,
        )
        if outcome.status == "rejected" and outcome.error is not None:
            await send_non_pinging_reply(
                context=context,
                message=format_fame_error_message(error=outcome.error),
            )
            return
        if outcome.status != "success" or outcome.page is None or outcome.embed_color is None:
            await send_non_pinging_reply(context=context, message=GENERIC_ERROR)
            return

        if outcome.page.total_pages <= 1:
            embed = build_fame_board_table_embed(
                entries=outcome.page.entries,
                display_names=outcome.display_names,
                embed_color=outcome.embed_color,
                guild=context.guild,
                page=outcome.page.page,
                page_size=outcome.page.page_size,
                total_count=outcome.page.total_count,
            )
            await send_non_pinging_reply(context=context, embed=embed)
            return

        view = FameBoardView(
            db=self.bot.db,
            author_id=context.author.id,
            board_page=outcome.page,
            display_names=outcome.display_names,
            embed_color=outcome.embed_color,
            guild=context.guild,
            bot=self.bot,
        )
        view.message = await send_non_pinging_reply(
            context=context,
            embed=view.build_current_embed(),
            view=view,
        )

    @commands.group(name="defame", invoke_without_command=True, case_insensitive=True)
    async def defame_group(self, context: commands.Context, *, args: str | None = None) -> None:
        """Drops fame by 1 for one or more mentioned users, or shows usage without arguments."""
        await self._handle_fame_mention(
            context=context,
            args=args,
            action="drop",
            action_past="dropped",
            delta=-1,
            source=FameSource.DEFAME_MENTION_COMMAND,
            doc=DEFAME_COMMAND_DOCS,
            command_path="defame",
        )

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        """Silently adjusts a message author's fame when a configured fame/defame reaction is added."""
        await process_reaction_fame(bot=self.bot, db=self.bot.db, payload=payload)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(FameCog(bot))
