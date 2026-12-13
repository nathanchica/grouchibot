import argparse
import asyncio
import logging
import os
import sys

import discord
from dotenv import load_dotenv

from core.bot import GrouchiBot

# Load environment variables
load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
DEFAULT_GUILD_ID = os.getenv("DISCORD_GUILD_ID")

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s]: %(message)s",
)
logger = logging.getLogger("sync")


async def main():
    parser = argparse.ArgumentParser(description="Sync Grouchibot slash commands with Discord.")
    parser.add_argument(
        "--guild",
        type=int,
        default=int(DEFAULT_GUILD_ID) if DEFAULT_GUILD_ID else None,
        help="Guild (Server) ID to sync commands to (defaults to DISCORD_GUILD_ID in .env)",
    )
    parser.add_argument(
        "--global",
        dest="is_global",
        action="store_true",
        help="Sync commands globally to all guilds instead of a specific guild",
    )
    parser.add_argument(
        "--clear",
        action="store_true",
        help="Clear all slash commands from the target guild/global",
    )

    args = parser.parse_args()

    if not TOKEN or TOKEN == "your_bot_token_here":
        logger.error("DISCORD_TOKEN is missing or not set in .env! Please add your bot token before syncing.")
        sys.exit(1)

    bot = GrouchiBot(connect_db=False)

    async with bot:
        logger.info("Logging into Discord to sync application commands...")
        await bot.login(TOKEN)
        # Note: setup_hook() has executed at this point, so all cogs in cogs/ are loaded!

        if args.clear:
            if args.is_global:
                logger.info("Clearing all global slash commands...")
                bot.tree.clear_commands(guild=None)
                await bot.tree.sync()
                logger.info("Cleared all global slash commands.")
            elif args.guild:
                guild_obj = discord.Object(id=args.guild)
                logger.info("Clearing all slash commands in guild %s...", args.guild)
                bot.tree.clear_commands(guild=guild_obj)
                await bot.tree.sync(guild=guild_obj)
                logger.info("Cleared all slash commands in guild %s.", args.guild)
            else:
                logger.error("Specify --guild <ID> or --global when clearing commands.")
            return

        if args.is_global:
            logger.info("Syncing slash commands globally (may take up to 1 hour to propagate)...")
            synced = await bot.tree.sync()
            logger.info("Successfully synced %d global command(s):", len(synced))
            for cmd in synced:
                logger.info("  /%s", cmd.name)
        elif args.guild:
            guild_obj = discord.Object(id=args.guild)
            bot.tree.copy_global_to(guild=guild_obj)
            logger.info("Syncing slash commands to guild %s...", args.guild)
            synced = await bot.tree.sync(guild=guild_obj)
            logger.info("Successfully synced %d command(s) to guild %s:", len(synced), args.guild)
            for cmd in synced:
                logger.info("  /%s", cmd.name)
        else:
            logger.warning(
                "No DISCORD_GUILD_ID set in .env and --global was not specified.\n"
                "To sync instantly to your test server: set DISCORD_GUILD_ID in .env or run with "
                "--guild <ID>.\n"
                "To sync globally to all servers: run with --global."
            )


if __name__ == "__main__":
    asyncio.run(main())
