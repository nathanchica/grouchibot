from dataclasses import dataclass, replace
from datetime import datetime
from typing import Self

import discord
from discord.ext import commands
from motor.motor_asyncio import AsyncIOMotorDatabase

from utils.experimentation import FeatureFlag, is_feature_enabled

UserTarget = discord.User | discord.Member | int


def resolve_user_target_id(*, target: UserTarget) -> int:
    """Extracts a validated integer Discord user ID from a `User`, `Member`, or `int`."""
    if isinstance(target, bool):
        raise TypeError("target must be a discord.User, discord.Member, or int, not bool")
    if isinstance(target, int):
        return target
    raw_id = getattr(target, "id", None)
    if isinstance(raw_id, int) and not isinstance(raw_id, bool):
        return raw_id
    raise TypeError("target must be a discord.User, discord.Member, or int")


@dataclass(frozen=True, slots=True)
class GuildContext:
    """Immutable per-request execution context for guild-scoped service operations."""

    db: AsyncIOMotorDatabase | None
    guild_id: int
    guild: discord.Guild | None = None
    bot: discord.Client | None = None
    now: datetime | None = None

    def __post_init__(self) -> None:
        if isinstance(self.guild_id, bool) or not isinstance(self.guild_id, int):
            raise TypeError("guild_id must be an int")
        if self.guild is not None:
            raw_id = getattr(self.guild, "id", None)
            if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id != self.guild_id:
                raise ValueError(f"guild.id ({raw_id}) does not match guild_id ({self.guild_id})")

    @property
    def server_id(self) -> str:
        """Returns the string-encoded guild ID used by MongoDB queries."""
        return str(self.guild_id)

    @classmethod
    def from_guild(
        cls,
        *,
        db: AsyncIOMotorDatabase | None,
        guild: discord.Guild,
        bot: discord.Client | None = None,
        now: datetime | None = None,
    ) -> Self:
        """Builds a GuildContext from a resolved Discord Guild."""
        return cls(db=db, guild_id=guild.id, guild=guild, bot=bot, now=now)

    @classmethod
    def from_interaction(
        cls,
        *,
        db: AsyncIOMotorDatabase | None,
        interaction: discord.Interaction,
        bot: discord.Client | None = None,
        now: datetime | None = None,
    ) -> Self:
        """Builds a GuildContext from an Interaction, supporting partial/autocomplete guild_id fallback."""
        guild = getattr(interaction, "guild", None)
        guild_obj_id = getattr(guild, "id", None)
        raw_guild_id = getattr(interaction, "guild_id", None)
        if isinstance(guild_obj_id, int) and not isinstance(guild_obj_id, bool):
            resolved_guild_id = guild_obj_id
        elif isinstance(raw_guild_id, int) and not isinstance(raw_guild_id, bool):
            resolved_guild_id = raw_guild_id
            guild = None
        else:
            raise ValueError("interaction must have a guild or guild_id to build GuildContext")
        resolved_bot = bot if bot is not None else getattr(interaction, "client", None)
        return cls(db=db, guild_id=resolved_guild_id, guild=guild, bot=resolved_bot, now=now)

    @classmethod
    def from_command(
        cls,
        *,
        context: commands.Context,
        db: AsyncIOMotorDatabase | None = None,
        bot: discord.Client | None = None,
        now: datetime | None = None,
        require_db: bool = True,
    ) -> Self:
        """Builds a GuildContext from a prefix/mention command Context."""
        guild = getattr(context, "guild", None)
        guild_id = getattr(guild, "id", None)
        if guild is None or not isinstance(guild_id, int) or isinstance(guild_id, bool):
            raise ValueError("context.guild is required to build GuildContext")
        resolved_bot = bot if bot is not None else getattr(context, "bot", None)
        resolved_db = db if db is not None else getattr(resolved_bot, "db", None)
        if require_db and resolved_db is None and not is_feature_enabled(FeatureFlag.USE_POSTGRES):
            raise RuntimeError("Database handle is unavailable")
        return cls(db=resolved_db, guild_id=guild_id, guild=guild, bot=resolved_bot, now=now)

    def with_now(self, *, now: datetime | None) -> Self:
        """Returns a copy of this GuildContext with an updated `now` timestamp."""
        return replace(self, now=now)
