from dataclasses import dataclass, replace
from datetime import datetime
from typing import Self

import discord
from discord.ext import commands

from domain.server_config.constants import DEFAULT_EMBED_COLOR
from services.context import GuildContext
from utils.validation import is_strict_int


@dataclass(frozen=True, slots=True)
class ViewContext:
    """Immutable execution and theming context passed into caller-owned interactive views."""

    author_id: int
    embed_color: int = DEFAULT_EMBED_COLOR.hex_value
    guild: discord.Guild | None = None
    bot: discord.Client | None = None

    def __post_init__(self) -> None:
        # Guard against booleans (subclass of int) and non-int values passed from untyped callers.
        if not is_strict_int(self.author_id):
            raise TypeError("author_id must be an int")

    @classmethod
    def from_interaction(
        cls,
        *,
        interaction: discord.Interaction,
        embed_color: int = DEFAULT_EMBED_COLOR.hex_value,
        bot: discord.Client | None = None,
    ) -> Self:
        """Builds a ViewContext from a Discord Interaction."""
        resolved_bot = bot if bot is not None else getattr(interaction, "client", None)
        return cls(
            author_id=interaction.user.id,
            embed_color=embed_color,
            guild=getattr(interaction, "guild", None),
            bot=resolved_bot,
        )

    @classmethod
    def from_command(
        cls,
        *,
        context: commands.Context,
        bot: discord.Client | None = None,
        embed_color: int = DEFAULT_EMBED_COLOR.hex_value,
    ) -> Self:
        """Builds a ViewContext from a prefix/mention command Context."""
        resolved_bot = bot if bot is not None else getattr(context, "bot", None)
        return cls(
            author_id=context.author.id,
            embed_color=embed_color,
            guild=getattr(context, "guild", None),
            bot=resolved_bot,
        )

    def with_interaction(self, *, interaction: discord.Interaction) -> Self:
        """Returns a ViewContext preferring `interaction.guild` and backfilling `bot` when unset."""
        interaction_guild = getattr(interaction, "guild", None)
        guild = interaction_guild if interaction_guild is not None else self.guild
        bot = self.bot if self.bot is not None else getattr(interaction, "client", None)
        if guild is self.guild and bot is self.bot:
            return self
        return replace(self, guild=guild, bot=bot)

    def to_guild_context(
        self,
        *,
        interaction: discord.Interaction | None = None,
        curr_time: datetime | None = None,
    ) -> GuildContext:
        """Builds a GuildContext, preferring `interaction.guild` and backfilling `bot` when unset."""
        refreshed = self.with_interaction(interaction=interaction) if interaction is not None else self
        if refreshed.guild is None:
            raise ValueError("guild is required to build GuildContext")
        return GuildContext.from_guild(
            guild=refreshed.guild,
            bot=refreshed.bot,
            curr_time=curr_time,
        )


class ViewContextMixin:
    """Provides context attribute shortcuts and interaction sync backed by `self.view_ctx`."""

    view_ctx: ViewContext

    def sync_guild_context(
        self,
        *,
        interaction: discord.Interaction,
        curr_time: datetime | None = None,
    ) -> GuildContext:
        """Updates `self.view_ctx` from `interaction` and returns the resulting `GuildContext`."""
        self.view_ctx = self.view_ctx.with_interaction(interaction=interaction)
        return self.view_ctx.to_guild_context(curr_time=curr_time)

    @property
    def author_id(self) -> int:
        """Returns the view owner's Discord user ID from `view_ctx`."""
        return self.view_ctx.author_id

    @property
    def embed_color(self) -> int:
        """Returns the server's embed accent color from `view_ctx`."""
        return self.view_ctx.embed_color

    @property
    def guild(self) -> discord.Guild | None:
        """Returns the cached Discord Guild from `view_ctx`, if available."""
        return self.view_ctx.guild

    @property
    def bot(self) -> discord.Client | None:
        """Returns the Discord Client/Bot from `view_ctx`, if available."""
        return self.view_ctx.bot
