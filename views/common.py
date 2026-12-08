import logging
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Final, Self, assert_never

import discord
from discord.ext import commands
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.constants import DEFAULT_EMBED_COLOR
from db.models import ServerConfig
from services.common import UserRestriction, UserRestrictionKind, authorize_server_admin, check_user_restriction
from services.context import GuildContext
from services.errors import (
    DATABASE_UNAVAILABLE_ERRORS,
    AdminPermissionError,
    RestrictionVerificationError,
    is_database_error,
)
from utils.constants import (
    ADMIN_PERMISSION_ERROR,
    BOT_ACCESS_DENIED_ERROR,
    CONFIG_LOAD_ERROR,
    GENERIC_ERROR,
    GUILD_ONLY_ERROR,
)
from utils.duration import (
    DEFAULT_MAX_DURATION_SECONDS,
    DEFAULT_MIN_DURATION_SECONDS,
    DurationErrorCode,
    DurationErrorContext,
)
from utils.experimentation import FeatureFlag, is_feature_enabled
from utils.interactions import send_ephemeral_notice
from utils.text import format_code_preview, format_discord_timestamp

logger = logging.getLogger(__name__)

CALLER_ONLY_CONTROL_ERROR: Final[str] = "Only the admin who ran this command can use these controls."
CALLER_ONLY_USER_CONTROL_ERROR: Final[str] = "Only the user who ran this command can use these controls."


@dataclass(frozen=True, slots=True)
class ViewContext:
    """Immutable execution and theming context passed into caller-owned interactive views."""

    db: AsyncIOMotorDatabase | None
    author_id: int
    embed_color: int = DEFAULT_EMBED_COLOR.hex_value
    guild: discord.Guild | None = None
    bot: discord.Client | None = None

    def __post_init__(self) -> None:
        if isinstance(self.author_id, bool) or not isinstance(self.author_id, int):
            raise TypeError("author_id must be an int")

    @classmethod
    def from_interaction(
        cls,
        *,
        db: AsyncIOMotorDatabase | None,
        interaction: discord.Interaction,
        embed_color: int = DEFAULT_EMBED_COLOR.hex_value,
        bot: discord.Client | None = None,
    ) -> Self:
        """Builds a ViewContext from a Discord Interaction."""
        resolved_bot = bot if bot is not None else getattr(interaction, "client", None)
        return cls(
            db=db,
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
        db: AsyncIOMotorDatabase | None = None,
        bot: discord.Client | None = None,
        embed_color: int = DEFAULT_EMBED_COLOR.hex_value,
    ) -> Self:
        """Builds a ViewContext from a prefix/mention command Context."""
        resolved_bot = bot if bot is not None else getattr(context, "bot", None)
        resolved_db = db if db is not None else getattr(resolved_bot, "db", None)
        if resolved_db is None and not is_feature_enabled(FeatureFlag.USE_POSTGRES):
            raise RuntimeError("Database handle is unavailable")
        return cls(
            db=resolved_db,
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
        now: datetime | None = None,
    ) -> GuildContext:
        """Builds a GuildContext, preferring `interaction.guild` and backfilling `bot` when unset."""
        refreshed = self.with_interaction(interaction=interaction) if interaction is not None else self
        if refreshed.guild is None:
            raise ValueError("guild is required to build GuildContext")
        return GuildContext.from_guild(
            db=refreshed.db,
            guild=refreshed.guild,
            bot=refreshed.bot,
            now=now,
        )


class ViewContextMixin:
    """Provides context attribute shortcuts and interaction sync backed by `self.view_ctx`."""

    view_ctx: ViewContext

    def sync_guild_context(
        self,
        *,
        interaction: discord.Interaction,
        now: datetime | None = None,
    ) -> GuildContext:
        """Updates `self.view_ctx` from `interaction` and returns the resulting `GuildContext`."""
        self.view_ctx = self.view_ctx.with_interaction(interaction=interaction)
        return self.view_ctx.to_guild_context(now=now)

    @property
    def db(self) -> AsyncIOMotorDatabase:
        """Returns the database handle from `view_ctx`."""
        return self.view_ctx.db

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


def format_timeout_notice(*, expires_at: datetime) -> str:
    """Formats the user-facing message shown when a timed-out user attempts an action."""
    return f"You are timed out from using bot commands until {format_discord_timestamp(timestamp=expires_at)}."


def format_user_restriction_notice(*, restriction: UserRestriction) -> str:
    """Formats the user-facing message shown when a restricted user attempts an action."""
    match restriction.kind:
        case UserRestrictionKind.BLOCKED_ROLE:
            return BOT_ACCESS_DENIED_ERROR
        case UserRestrictionKind.TIMEOUT:
            if restriction.expires_at is None:
                raise ValueError("Timeout restriction requires expires_at")
            return format_timeout_notice(expires_at=restriction.expires_at)
        case _:
            assert_never(restriction.kind)


def _format_duration_bound(*, seconds: int) -> str:
    """Formats a positive whole-second duration bound using its largest exact unit."""
    units = (
        (365 * 24 * 60 * 60, "year", "years"),
        (24 * 60 * 60, "day", "days"),
        (60 * 60, "hour", "hours"),
        (60, "minute", "minutes"),
    )
    for unit_seconds, singular, plural in units:
        if seconds % unit_seconds == 0:
            count = seconds // unit_seconds
            unit_label = singular if count == 1 else plural
            return f"{count} {unit_label}"
    unit_label = "second" if seconds == 1 else "seconds"
    return f"{seconds} {unit_label}"


def format_duration_error(
    *,
    code: DurationErrorCode,
    context: DurationErrorContext | None = None,
    label: str,
    examples: str,
) -> str:
    """Formats a user-facing validation error for invalid duration strings."""
    raw_value = context.raw_value if context is not None else None
    min_seconds = (
        context.min_seconds if context is not None and context.min_seconds is not None else DEFAULT_MIN_DURATION_SECONDS
    )
    max_seconds = (
        context.max_seconds if context is not None and context.max_seconds is not None else DEFAULT_MAX_DURATION_SECONDS
    )
    match code:
        case DurationErrorCode.MISSING:
            return f"Please specify a {label.lower()} duration (e.g. {examples})."
        case DurationErrorCode.MISSING_UNIT:
            safe_preview = format_code_preview(text=raw_value or "")
            return f"Please include a time unit with `{safe_preview}` (e.g. {examples})."
        case DurationErrorCode.UNPARSEABLE:
            safe_preview = format_code_preview(text=raw_value or "")
            return f"Could not understand duration `{safe_preview}`. Try something like {examples}."
        case DurationErrorCode.NON_POSITIVE:
            return f"{label} duration must be greater than zero."
        case DurationErrorCode.TOO_SHORT:
            return f"{label} duration must be at least {_format_duration_bound(seconds=min_seconds)}."
        case DurationErrorCode.TOO_LONG:
            return f"{label} duration cannot exceed {_format_duration_bound(seconds=max_seconds)}."
        case _:
            assert_never(code)


def sanitize_db_error_message(*, err: BaseException, fallback: str) -> str:
    """Returns GENERIC_ERROR for database/connectivity errors, or `fallback` otherwise."""
    return GENERIC_ERROR if is_database_error(exc=err) else fallback


async def _authorize_not_restricted(
    *,
    interaction: discord.Interaction,
    db: AsyncIOMotorDatabase | None,
    guild_id: int,
) -> bool:
    try:
        restriction = await check_user_restriction(
            db=db,
            guild_id=guild_id,
            user=interaction.user,
            guild=interaction.guild,
        )
    except (*DATABASE_UNAVAILABLE_ERRORS, RestrictionVerificationError):
        await send_ephemeral_notice(interaction=interaction, message=GENERIC_ERROR)
        return False
    if restriction is not None:
        await send_ephemeral_notice(
            interaction=interaction,
            message=format_user_restriction_notice(restriction=restriction),
        )
        return False

    return True


async def authorize_guild_user_interaction(
    *,
    interaction: discord.Interaction,
    db: AsyncIOMotorDatabase,
) -> bool:
    """Verifies guild presence and restriction status for shared interactive controls and modals."""
    if interaction.guild is None:
        await send_ephemeral_notice(interaction=interaction, message=GUILD_ONLY_ERROR)
        return False

    return await _authorize_not_restricted(
        interaction=interaction,
        db=db,
        guild_id=interaction.guild.id,
    )


async def authorize_caller_interaction(
    *,
    interaction: discord.Interaction,
    author_id: int,
    db: AsyncIOMotorDatabase,
    caller_error: str = CALLER_ONLY_CONTROL_ERROR,
) -> bool:
    """Verifies guild, caller identity, and restriction status without checking admin permissions."""
    if interaction.guild is None:
        await send_ephemeral_notice(interaction=interaction, message=GUILD_ONLY_ERROR)
        return False

    if interaction.user.id != author_id:
        await send_ephemeral_notice(interaction=interaction, message=caller_error)
        return False

    return await _authorize_not_restricted(
        interaction=interaction,
        db=db,
        guild_id=interaction.guild.id,
    )


async def authorize_admin_config(
    *,
    interaction: discord.Interaction,
    author_id: int,
    db: AsyncIOMotorDatabase,
) -> ServerConfig | None:
    """Verifies caller, restriction status, and current admin permission, returning the latest ServerConfig or None."""
    if not await authorize_caller_interaction(
        interaction=interaction,
        author_id=author_id,
        db=db,
    ):
        return None

    try:
        return await authorize_server_admin(
            db=db,
            guild_id=interaction.guild.id,
            user=interaction.user,
        )
    except AdminPermissionError:
        await send_ephemeral_notice(interaction=interaction, message=ADMIN_PERMISSION_ERROR)
        return None
    except Exception as err:
        logger.exception("Failed to load server config for server %s", interaction.guild.id)
        await send_ephemeral_notice(
            interaction=interaction,
            message=sanitize_db_error_message(err=err, fallback=CONFIG_LOAD_ERROR),
        )
        return None


async def authorize_admin_interaction(
    *,
    interaction: discord.Interaction,
    author_id: int,
    db: AsyncIOMotorDatabase,
) -> bool:
    """Verifies guild, caller identity, restriction status, and current admin permission."""
    return (
        await authorize_admin_config(
            interaction=interaction,
            author_id=author_id,
            db=db,
        )
        is not None
    )
