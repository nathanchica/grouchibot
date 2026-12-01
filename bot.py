import logging
import os
import sys
from datetime import UTC, datetime, timedelta

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

from db import close_mongo_client, fetch_active_timeout, get_database, init_db, ping_database
from utils.text import escape_discord_text
from utils.timeouts import format_timeout_notice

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
TIMED_OUT_REPLY_DELETE_AFTER_SECONDS = 10.0


class UserTimedOutCommandError(commands.CheckFailure):
    """Raised when a timed-out user attempts to invoke a mention command."""

    def __init__(self, *, expires_at: datetime):
        self.expires_at = expires_at
        super().__init__(f"User is timed out until {expires_at.isoformat()}")


class UserTimedOutAppError(app_commands.CheckFailure):
    """Raised when a timed-out user attempts to invoke an application command."""

    def __init__(self, *, expires_at: datetime):
        self.expires_at = expires_at
        super().__init__(f"User is timed out until {expires_at.isoformat()}")


class GrouchiCommandTree(app_commands.CommandTree):
    """Application command tree enforcing per-server user timeouts globally."""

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

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        timeout = await fetch_active_timeout(
            db=getattr(interaction.client, "db", None),
            guild_id=self._resolve_guild_id(interaction),
            user_id=interaction.user.id,
        )
        if timeout is None:
            return True
        if interaction.type is discord.InteractionType.autocomplete:
            try:
                await interaction.response.autocomplete([])
            except discord.HTTPException:
                logger.debug("Failed to respond to timed-out autocomplete interaction", exc_info=True)
            return False
        raise UserTimedOutAppError(expires_at=timeout.expires_at)

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
        /,
    ) -> None:
        if isinstance(error, UserTimedOutAppError):
            notice = format_timeout_notice(expires_at=error.expires_at)
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(notice, ephemeral=True)
                else:
                    await interaction.response.send_message(notice, ephemeral=True)
            except discord.HTTPException:
                logger.warning(
                    "Failed to send ephemeral timeout notice in server %s",
                    self._resolve_guild_id(interaction),
                    exc_info=True,
                )
            return
        await super().on_error(interaction, error)


class GrouchiBot(commands.Bot):
    def __init__(self, connect_db: bool = True):
        intents = discord.Intents.default()
        super().__init__(
            command_prefix=commands.when_mentioned,
            help_command=None,
            intents=intents,
            strip_after_prefix=True,
            case_insensitive=True,
            tree_cls=GrouchiCommandTree,
        )
        self.db = None
        self.connect_db = connect_db
        self.add_check(self._check_user_not_timed_out)

    async def _check_user_not_timed_out(self, context: commands.Context) -> bool:
        """Global mention command check blocking users with an active server timeout."""
        guild = getattr(context, "guild", None)
        author = getattr(context, "author", None)
        if guild is None or author is None:
            return True
        timeout = await fetch_active_timeout(
            db=self.db,
            guild_id=guild.id,
            user_id=author.id,
        )
        if timeout is not None:
            raise UserTimedOutCommandError(expires_at=timeout.expires_at)
        return True

    async def setup_hook(self):
        # Initialize MongoDB connection if connect_db is True and MONGODB_URI is provided
        if self.connect_db:
            mongo_uri = os.getenv("MONGODB_URI")
            if mongo_uri and mongo_uri != "your_mongodb_uri_here":
                try:
                    self.db = get_database()
                    await ping_database(self.db)
                    await init_db(self.db)
                    logger.info("MongoDB Atlas connected and initialized: %s", self.db.name)
                except Exception as e:
                    logger.error("Failed to connect/initialize MongoDB: %s", e, exc_info=True)
                    raise
            else:
                logger.warning(
                    "MONGODB_URI is not set in .env. MongoDB features will remain uninitialized until configured."
                )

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

    async def close(self):
        if self.connect_db:
            await close_mongo_client()
        await super().close()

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

    async def _send_timeout_reply(self, *, context: commands.Context, expires_at: datetime) -> None:
        """Sends a non-pinging auto-deleting timeout notice in response to a mention command."""
        try:
            await context.reply(
                format_timeout_notice(expires_at=expires_at),
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
                delete_after=TIMED_OUT_REPLY_DELETE_AFTER_SECONDS,
            )
        except discord.HTTPException:
            logger.warning(
                "Failed to send timeout reply in channel %s",
                getattr(context.channel, "id", None),
                exc_info=True,
            )

    async def on_command_error(self, context: commands.Context, exception: commands.CommandError, /) -> None:
        if isinstance(exception, UserTimedOutCommandError):
            await self._send_timeout_reply(context=context, expires_at=exception.expires_at)
            return

        # Reply cleanly on unknown @bot commands instead of silently ignoring or logging CommandNotFound tracebacks.
        if isinstance(exception, commands.CommandNotFound):
            raw_command = context.invoked_with.strip() if isinstance(context.invoked_with, str) else ""
            if not raw_command:
                return
            guild = getattr(context, "guild", None)
            author = getattr(context, "author", None)
            if guild is not None and author is not None:
                timeout = await fetch_active_timeout(
                    db=self.db,
                    guild_id=guild.id,
                    user_id=author.id,
                )
                if timeout is not None:
                    await self._send_timeout_reply(context=context, expires_at=timeout.expires_at)
                    return
            truncated_command = (
                f"{raw_command[:MAX_UNKNOWN_COMMAND_DISPLAY_LENGTH]}..."
                if len(raw_command) > MAX_UNKNOWN_COMMAND_DISPLAY_LENGTH
                else raw_command
            )
            safe_command = escape_discord_text(text=truncated_command)
            try:
                await context.reply(
                    f'No command called "{safe_command}" found.',
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                logger.warning(
                    "Failed to send CommandNotFound reply in channel %s",
                    getattr(context.channel, "id", None),
                    exc_info=True,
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

    bot.run(TOKEN)


if __name__ == "__main__":
    main()
