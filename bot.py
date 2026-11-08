import os
import sys
import logging

import discord
from discord.ext import commands
from dotenv import load_dotenv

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


class GrouchiBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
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
