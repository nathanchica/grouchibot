import logging
import os
import sys
from datetime import UTC, datetime, timedelta

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorDatabase

from data.client import (
    close_client as close_postgres_client,
)
from data.client import (
    init_client as init_postgres_client,
)
from data.client import (
    is_configured_database_url,
)
from data.client import (
    ping_database as ping_postgres_database,
)
from db.client import close_mongo_client, get_database, is_configured_mongo_uri, ping_database
from db.setup import init_db
from handlers.common import is_mention_command_succeeded
from services.common import UserRestriction, check_user_restriction
from services.errors import DATABASE_UNAVAILABLE_ERRORS, RestrictionVerificationError, is_database_error
from utils.alerting import (
    DiscordErrorAlertHandler,
    is_configured_alert_webhook_url,
    require_alert_webhook_url,
)
from utils.constants import GENERIC_ERROR
from utils.experimentation import FeatureFlag, is_feature_enabled
from utils.idempotency import IdempotencyGuard, extract_message_idempotency_key
from utils.interactions import send_ephemeral_notice, send_non_pinging_reply
from utils.text import escape_discord_text
from views.common import format_user_restriction_notice

# Load environment variables from .env file
load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = os.getenv("DISCORD_GUILD_ID")

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("grouchibot")


MAX_UNKNOWN_COMMAND_DISPLAY_LENGTH = 64
COMMAND_EDIT_MAX_AGE = timedelta(minutes=15)
RESTRICTED_REPLY_DELETE_AFTER_SECONDS = 10.0


class UserRestrictedCommandError(commands.CheckFailure):
    """Raised when a restricted user (blocked role or active timeout) attempts to invoke a mention command."""

    def __init__(self, *, restriction: UserRestriction):
        self.restriction = restriction
        super().__init__(f"User is restricted from bot commands ({restriction.kind.value})")


class UserRestrictedAppError(app_commands.CheckFailure):
    """Raised when a restricted user (blocked role or active timeout) attempts to invoke an application command."""

    def __init__(self, *, restriction: UserRestriction):
        self.restriction = restriction
        super().__init__(f"User is restricted from bot commands ({restriction.kind.value})")


class DatabaseUnavailableCommandError(commands.CheckFailure):
    """Raised when a mention command cannot run because the database is unavailable or unreachable."""


class DatabaseUnavailableAppError(app_commands.CheckFailure):
    """Raised when an application command cannot run because the database is unavailable or unreachable."""


class RestrictionVerificationCommandError(commands.CheckFailure):
    """Raised when a mention command cannot verify member roles against a configured role blocklist."""


class RestrictionVerificationAppError(app_commands.CheckFailure):
    """Raised when an application command cannot verify member roles against a configured role blocklist."""


class GrouchiCommandTree(app_commands.CommandTree):
    """Application command tree enforcing per-server user restrictions and global DB error handling."""

    @staticmethod
    def _resolve_guild_id(interaction: discord.Interaction) -> int | None:
        guild = getattr(interaction, "guild", None)
        guild_id = getattr(guild, "id", None)
        if guild_id is not None:
            return guild_id
        raw_guild_id = getattr(interaction, "guild_id", None)
        if isinstance(raw_guild_id, int) and not isinstance(raw_guild_id, bool):
            return raw_guild_id
        return None

    @staticmethod
    async def _send_empty_autocomplete(*, interaction: discord.Interaction) -> None:
        try:
            await interaction.response.autocomplete([])
        except discord.HTTPException:
            logger.debug("Failed to respond to blocked autocomplete interaction", exc_info=True)

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        db = getattr(interaction.client, "db", None)
        is_autocomplete = interaction.type is discord.InteractionType.autocomplete

        try:
            restriction = await check_user_restriction(
                db=db,
                guild_id=self._resolve_guild_id(interaction),
                user=interaction.user,
                guild=getattr(interaction, "guild", None),
            )
        except DATABASE_UNAVAILABLE_ERRORS as err:
            if is_autocomplete:
                await self._send_empty_autocomplete(interaction=interaction)
                return False
            raise DatabaseUnavailableAppError("Failed to verify user restriction status.") from err
        except RestrictionVerificationError as err:
            if is_autocomplete:
                await self._send_empty_autocomplete(interaction=interaction)
                return False
            raise RestrictionVerificationAppError("Failed to verify user restriction status.") from err

        if restriction is not None:
            if is_autocomplete:
                await self._send_empty_autocomplete(interaction=interaction)
                return False
            raise UserRestrictedAppError(restriction=restriction)

        return True

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
        /,
    ) -> None:
        if isinstance(error, UserRestrictedAppError):
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_user_restriction_notice(restriction=error.restriction),
            )
            return

        original = getattr(error, "original", error)
        if isinstance(error, RestrictionVerificationAppError):
            await send_ephemeral_notice(interaction=interaction, message=GENERIC_ERROR)
            return
        if isinstance(error, DatabaseUnavailableAppError) or is_database_error(exc=original):
            if not isinstance(error, DatabaseUnavailableAppError):
                logger.exception(
                    "Database error during app command %r in server %s",
                    getattr(getattr(interaction, "command", None), "qualified_name", None),
                    self._resolve_guild_id(interaction),
                    exc_info=original,
                )
            await send_ephemeral_notice(interaction=interaction, message=GENERIC_ERROR)
            return

        await super().on_error(interaction, error)


class GrouchiBot(commands.Bot):
    def __init__(self, connect_db: bool = True, *, enable_error_alerts: bool | None = None):
        intents = discord.Intents.default()
        super().__init__(
            command_prefix=commands.when_mentioned,
            help_command=None,
            intents=intents,
            strip_after_prefix=True,
            case_insensitive=True,
            tree_cls=GrouchiCommandTree,
        )
        self.db: AsyncIOMotorDatabase | None = None
        self.connect_db = connect_db
        self.enable_error_alerts: bool = connect_db if enable_error_alerts is None else enable_error_alerts
        self.error_alert_handler: DiscordErrorAlertHandler | None = None
        self.mention_idempotency: IdempotencyGuard[tuple[str, str]] = IdempotencyGuard()
        self.add_check(self._check_user_not_restricted)

    @staticmethod
    def _is_edited_message(context: commands.Context) -> bool:
        return isinstance(getattr(getattr(context, "message", None), "edited_at", None), datetime)

    async def _check_user_not_restricted(self, context: commands.Context) -> bool:
        """Global mention command check blocking users with a blocked role or active server timeout."""
        guild = getattr(context, "guild", None)
        author = getattr(context, "author", None)
        if guild is None or author is None:
            return True
        try:
            restriction = await check_user_restriction(
                db=self.db,
                guild_id=guild.id,
                user=author,
                guild=guild,
                refresh_member=self._is_edited_message(context),
            )
        except DATABASE_UNAVAILABLE_ERRORS as err:
            raise DatabaseUnavailableCommandError("Failed to verify user restriction status.") from err
        except RestrictionVerificationError as err:
            raise RestrictionVerificationCommandError("Failed to verify user restriction status.") from err
        if restriction is not None:
            raise UserRestrictedCommandError(restriction=restriction)
        return True

    async def setup_hook(self):
        alert_webhook_url: str | None = None
        if self.enable_error_alerts:
            alert_webhook_url = require_alert_webhook_url()

        # Require a live database connection on bot startup (sync.py passes connect_db=False).
        if self.connect_db:
            if is_feature_enabled(FeatureFlag.USE_POSTGRES):
                if not is_configured_database_url():
                    raise ValueError(
                        "DATABASE_URL is missing or not set in .env! "
                        "Please add your PostgreSQL connection string to .env before starting the bot."
                    )
                try:
                    init_postgres_client()
                    await ping_postgres_database()
                    self.db = None
                    logger.info("PostgreSQL connected and initialized.")
                except Exception as e:
                    self.db = None
                    logger.error("Failed to connect/initialize PostgreSQL: %s", e, exc_info=True)
                    raise
            else:
                if not is_configured_mongo_uri():
                    raise ValueError(
                        "MONGODB_URI is missing or not set in .env! "
                        "Please add your MongoDB connection string to .env before starting the bot."
                    )
                try:
                    db = get_database()
                    await ping_database(db)
                    await init_db(db)
                    self.db = db
                    logger.info("MongoDB Atlas connected and initialized: %s", self.db.name)
                except Exception as e:
                    self.db = None
                    logger.error("Failed to connect/initialize MongoDB: %s", e, exc_info=True)
                    raise

        # Dynamically load all cogs from the cogs/ directory
        cogs_dir = os.path.join(os.path.dirname(__file__), "cogs")
        if os.path.exists(cogs_dir):
            for filename in os.listdir(cogs_dir):
                if filename.endswith(".py") and not filename.startswith("_"):
                    extension = f"cogs.{filename[:-3]}"
                    try:
                        await self.load_extension(extension)
                        logger.info("Loaded cog: %s", extension)
                    except Exception as e:
                        logger.error("Failed to load cog %s: %s", extension, e, exc_info=True)
                        raise

        if self.enable_error_alerts and alert_webhook_url is not None:
            handler = DiscordErrorAlertHandler(webhook_url=alert_webhook_url)
            handler.start()
            self.error_alert_handler = handler
            logger.info("Discord runtime error webhook alerting enabled.")

    async def close(self):
        try:
            await super().close()
        finally:
            try:
                if self.error_alert_handler is not None:
                    handler = self.error_alert_handler
                    self.error_alert_handler = None
                    await handler.aclose()
            finally:
                try:
                    if self.connect_db:
                        if is_feature_enabled(FeatureFlag.USE_POSTGRES):
                            await close_postgres_client()
                        else:
                            await close_mongo_client()
                finally:
                    self.db = None

    async def invoke(self, context: commands.Context, /) -> None:
        """Deduplicates edited mention commands once a command invocation succeeds on that message."""
        if context.command is None and not context.invoked_with:
            await super().invoke(context)
            return

        key = extract_message_idempotency_key(message=context.message, guild=context.guild)
        if key is None:
            await super().invoke(context)
            return

        async with self.mention_idempotency.acquire(key):
            if self.mention_idempotency.contains(key):
                return
            await super().invoke(context)
            if is_mention_command_succeeded(context=context):
                self.mention_idempotency.mark(key)

    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        """Re-processes commands when a user edits a recent message's content or attachments."""
        if after.author.bot:
            return

        before_attachment_ids = [attachment.id for attachment in before.attachments]
        after_attachment_ids = [attachment.id for attachment in after.attachments]
        if before.content == after.content and before_attachment_ids == after_attachment_ids:
            return

        created_at = after.created_at if after.created_at.tzinfo is not None else after.created_at.replace(tzinfo=UTC)
        if datetime.now(UTC) - created_at > COMMAND_EDIT_MAX_AGE:
            return

        await self.process_commands(after)

    async def _send_restriction_reply(self, *, context: commands.Context, restriction: UserRestriction) -> None:
        """Sends a non-pinging auto-deleting restriction notice in response to a mention command."""
        await send_non_pinging_reply(
            context=context,
            message=format_user_restriction_notice(restriction=restriction),
            delete_after=RESTRICTED_REPLY_DELETE_AFTER_SECONDS,
        )

    async def on_command_error(self, context: commands.Context, exception: commands.CommandError, /) -> None:
        if isinstance(exception, UserRestrictedCommandError):
            await self._send_restriction_reply(context=context, restriction=exception.restriction)
            return

        original = getattr(exception, "original", exception)
        if isinstance(exception, RestrictionVerificationCommandError):
            await send_non_pinging_reply(context=context, message=GENERIC_ERROR)
            return
        if isinstance(exception, DatabaseUnavailableCommandError) or is_database_error(exc=original):
            if not isinstance(exception, DatabaseUnavailableCommandError):
                logger.exception(
                    "Database error during command %s in server %s",
                    getattr(getattr(context, "command", None), "qualified_name", None),
                    getattr(getattr(context, "guild", None), "id", None),
                    exc_info=original,
                )
            await send_non_pinging_reply(context=context, message=GENERIC_ERROR)
            return

        # Reply cleanly on unknown @bot commands instead of silently ignoring or logging CommandNotFound tracebacks.
        if isinstance(exception, commands.CommandNotFound):
            raw_command = context.invoked_with.strip() if isinstance(context.invoked_with, str) else ""
            if not raw_command:
                return
            guild = getattr(context, "guild", None)
            author = getattr(context, "author", None)
            if guild is not None and author is not None:
                try:
                    restriction = await check_user_restriction(
                        db=self.db,
                        guild_id=guild.id,
                        user=author,
                        guild=guild,
                        refresh_member=self._is_edited_message(context),
                    )
                except (*DATABASE_UNAVAILABLE_ERRORS, RestrictionVerificationError):
                    await send_non_pinging_reply(context=context, message=GENERIC_ERROR)
                    return
                if restriction is not None:
                    await self._send_restriction_reply(context=context, restriction=restriction)
                    return
            truncated_command = (
                f"{raw_command[:MAX_UNKNOWN_COMMAND_DISPLAY_LENGTH]}..."
                if len(raw_command) > MAX_UNKNOWN_COMMAND_DISPLAY_LENGTH
                else raw_command
            )
            safe_command = escape_discord_text(text=truncated_command)
            await send_non_pinging_reply(
                context=context,
                message=f'No command called "{safe_command}" found.',
            )
            return
        await super().on_command_error(context, exception)

    async def on_ready(self):
        logger.info("Logged in as %s (ID: %s)", self.user, self.user.id)
        logger.info("Grouchibot is online and ready!")


bot = GrouchiBot()


def main():
    if not TOKEN or TOKEN == "your_bot_token_here":
        logger.error(
            "DISCORD_TOKEN is missing or not set in .env! "
            "Please create a .env file based on .env.example and add your bot token."
        )
        sys.exit(1)

    if is_feature_enabled(FeatureFlag.USE_POSTGRES):
        if not is_configured_database_url():
            logger.error(
                "DATABASE_URL is missing or not set in .env! "
                "Please create a .env file based on .env.example and add your PostgreSQL connection string."
            )
            sys.exit(1)
    elif not is_configured_mongo_uri():
        logger.error(
            "MONGODB_URI is missing or not set in .env! "
            "Please create a .env file based on .env.example and add your MongoDB connection string."
        )
        sys.exit(1)

    if not is_configured_alert_webhook_url():
        logger.error(
            "ALERT_WEBHOOK_URL is missing or invalid in .env! "
            "Please create a .env file based on .env.example and add a valid Discord webhook URL."
        )
        sys.exit(1)

    bot.run(TOKEN)


if __name__ == "__main__":
    main()
