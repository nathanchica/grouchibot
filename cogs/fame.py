import discord
from discord import app_commands
from discord.ext import commands

from command_docs.fame import DEFAME_COMMAND_DOCS, FAME_COMMAND_DOCS
from db.constants import FameSource
from handlers.fame.mention import (
    handle_mention_fame,
    handle_mention_fame_board,
    handle_mention_fame_check,
)
from handlers.fame.reactions import handle_fame_reaction
from handlers.fame.slash import (
    handle_slash_adjust_fame,
    handle_slash_check_fame,
    handle_slash_fame_board,
    handle_slash_set_fame,
)
from utils.constants import MAX_FAME_MESSAGE_LENGTH
from utils.lock import KeyedAsyncLock
from views.fame.card import GiveFameButton


@app_commands.guild_only()
class FameCog(commands.GroupCog, group_name="fame", group_description="Fame related commands"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._mention_locks: KeyedAsyncLock[tuple[str, str]] = KeyedAsyncLock()

    async def cog_load(self) -> None:
        """Registers persistent fame UI components when the cog loads."""
        self.bot.add_dynamic_items(GiveFameButton)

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
        await handle_slash_adjust_fame(
            db=self.bot.db,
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
        await handle_slash_adjust_fame(
            db=self.bot.db,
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
        await handle_slash_set_fame(
            db=self.bot.db,
            interaction=interaction,
            user=user,
            value=value,
        )

    @app_commands.command(name="check", description="Check a user's fame level")
    @app_commands.describe(user="The server member to check (defaults to yourself)")
    async def check_fame(
        self,
        interaction: discord.Interaction,
        user: discord.Member | None = None,
    ) -> None:
        """Displays the fame level of a server member."""
        await handle_slash_check_fame(
            db=self.bot.db,
            interaction=interaction,
            user=user,
        )

    @app_commands.command(name="board", description="Fame report")
    async def board(self, interaction: discord.Interaction) -> None:
        """Placeholder for the fame board command."""
        await handle_slash_fame_board(
            db=self.bot.db,
            interaction=interaction,
        )

    @commands.group(name="fame", invoke_without_command=True, case_insensitive=True)
    async def fame_group(self, context: commands.Context, *, args: str | None = None) -> None:
        """Gives +1 fame to one or more mentioned users, or shows usage without arguments."""
        await handle_mention_fame(
            bot=self.bot,
            mention_locks=self._mention_locks,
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
        await handle_mention_fame_check(
            db=self.bot.db,
            context=context,
            args=args,
        )

    @fame_group.command(name="board")
    async def board_fame_mention(self, context: commands.Context, *, extra: str | None = None) -> None:
        """Displays the server's fame board ordered by fame descending with 7-day deltas."""
        await handle_mention_fame_board(
            bot=self.bot,
            context=context,
            extra=extra,
        )

    @commands.group(name="defame", invoke_without_command=True, case_insensitive=True)
    async def defame_group(self, context: commands.Context, *, args: str | None = None) -> None:
        """Drops fame by 1 for one or more mentioned users, or shows usage without arguments."""
        await handle_mention_fame(
            bot=self.bot,
            mention_locks=self._mention_locks,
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
        await handle_fame_reaction(bot=self.bot, db=self.bot.db, payload=payload)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(FameCog(bot))
