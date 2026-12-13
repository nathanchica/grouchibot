import logging
import os
import sys

from dotenv import load_dotenv

from core.bot import GrouchiBot
from data.client import is_configured_database_url
from utils.alerting import is_configured_alert_webhook_url

# Load environment variables from .env file
load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("grouchibot")

bot = GrouchiBot()


def main():
    if not TOKEN or TOKEN == "your_bot_token_here":
        logger.error(
            "DISCORD_TOKEN is missing or not set in .env! "
            "Please create a .env file based on .env.example and add your bot token."
        )
        sys.exit(1)

    if not is_configured_database_url():
        logger.error(
            "DATABASE_URL is missing or not set in .env! "
            "Please create a .env file based on .env.example and add your PostgreSQL connection string."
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
