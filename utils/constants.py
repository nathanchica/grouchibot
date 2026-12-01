from typing import Final

GUILD_ONLY_ERROR: Final[str] = "This command can only be used within a server."
ADMIN_PERMISSION_ERROR: Final[str] = "You do not have permission to use this command."
DB_UNAVAILABLE_ERROR: Final[str] = "Bot database is not configured. Cannot verify server admin permissions."
CONFIG_LOAD_ERROR: Final[str] = "Failed to verify your server admin permissions. Please try again later."
GENERIC_ERROR: Final[str] = "Something went wrong. Please try again later."
RATE_LIMITED_ERROR: Final[str] = "I'm being rate-limited by Discord right now. Please try again in a little while."
