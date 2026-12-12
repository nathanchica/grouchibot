import discord
from discord import app_commands
from discord.ext import commands

from command_docs.fame import DEFAME_COMMAND_DOCS, FAME_COMMAND_DOCS
from handlers.fame.mention import (
    handle_mention_fame,
    handle_mention_fame_board,
    handle_mention_fame_check,
)
from handlers.fame.reactions import FameMessageEditDebouncer, handle_fame_reaction
from handlers.fame.slash import (
    handle_slash_adjust_fame,
    handle_slash_check_fame,
    handle_slash_fame_board,
    handle_slash_set_fame,
)
from services.fame.common import (
    MENTION_DROP_FAME,
    MENTION_RAISE_FAME,
    SLASH_DROP_FAME,
    SLASH_RAISE_FAME,
)
from utils.interactions import SlashDeferPolicy, slash_defer_extras
from utils.lock import KeyedAsyncLock


@app_commands.guild_only()
class FameCog(commands.GroupCog, group_name="fame", group_description="Fame related commands"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._mention_locks: KeyedAsyncLock[tuple[int, int]] = KeyedAsyncLock()
        self._message_locks: KeyedAsyncLock[int] = KeyedAsyncLock()
        self._edit_debouncer = FameMessageEditDebouncer()

    async def cog_unload(self) -> None:
        """Cancels any pending debounced fame message edits on cog unload."""
        await self._edit_debouncer.aclose()

    @app_commands.command(
        name="raise",
        description="Raise a user's fame level by 1",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC),
    )
    @app_commands.describe(user="The server member to give fame to")
    async def raise_fame(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
    ) -> None:
        """Increments the target user's fame level by 1."""
        await handle_slash_adjust_fame(
            interaction=interaction,
            user=user,
            spec=SLASH_RAISE_FAME,
        )

    @app_commands.command(
        name="drop",
        description="Decrease a user's fame level by 1",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC),
    )
    @app_commands.describe(user="The server member to drop fame for")
    async def drop_fame(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
    ) -> None:
        """Decrements the target user's fame level by 1."""
        await handle_slash_adjust_fame(
            interaction=interaction,
            user=user,
            spec=SLASH_DROP_FAME,
        )

    @app_commands.command(
        name="set",
        description="(Admin only) Set a user's fame level to a specified value",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC),
    )
    @app_commands.describe(user="The server member to set fame for", value="The fame level to set")
    async def set_fame(self, interaction: discord.Interaction, *, user: discord.Member, value: int) -> None:
        """Overwrites the target user's fame level to a specified value."""
        await handle_slash_set_fame(
            interaction=interaction,
            user=user,
            value=value,
        )

    @app_commands.command(
        name="check",
        description="Check a user's fame level",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC),
    )
    @app_commands.describe(user="The server member to check (defaults to yourself)")
    async def check_fame(
        self,
        interaction: discord.Interaction,
        user: discord.Member | None = None,
    ) -> None:
        """Displays the fame level of a server member."""
        await handle_slash_check_fame(
            interaction=interaction,
            user=user,
        )

    @app_commands.command(
        name="board",
        description="View the server's fame board and 7-day changes",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC),
    )
    async def board(self, interaction: discord.Interaction) -> None:
        """Displays the server's fame board ordered by fame descending with 7-day deltas."""
        await handle_slash_fame_board(interaction=interaction)

    @commands.group(name="fame", invoke_without_command=True, case_insensitive=True)
    async def fame_group(self, context: commands.Context, *, args: str | None = None) -> None:
        """Gives +1 fame to one or more mentioned users, or shows usage without arguments."""
        await handle_mention_fame(
            bot=self.bot,
            mention_locks=self._mention_locks,
            context=context,
            args=args,
            spec=MENTION_RAISE_FAME,
            doc=FAME_COMMAND_DOCS,
            command_path="fame",
            message_locks=self._message_locks,
        )

    @fame_group.command(name="check")
    async def check_fame_mention(self, context: commands.Context, *, args: str | None = None) -> None:
        """Displays the fame profile of a mentioned server member."""
        await handle_mention_fame_check(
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
            spec=MENTION_DROP_FAME,
            doc=DEFAME_COMMAND_DOCS,
            command_path="defame",
            message_locks=self._message_locks,
        )

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        """Handles join-in reactions on `@bot fame` messages and 24h reaction fame on user messages."""
        await handle_fame_reaction(
            bot=self.bot,
            payload=payload,
            debouncer=self._edit_debouncer,
            message_locks=self._message_locks,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(FameCog(bot))
