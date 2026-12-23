from typing import Final

GUILD_ONLY_ERROR: Final[str] = "This command can only be used within a server."
ADMIN_PERMISSION_ERROR: Final[str] = "You do not have permission to use this command."
BOT_ACCESS_DENIED_ERROR: Final[str] = "You do not have permission to use this bot."
SERVER_CONFIG_LOAD_ERROR: Final[str] = "Failed to verify your server admin permissions. Please try again later."
GENERIC_ERROR: Final[str] = "Something went wrong. Please try again later."
RATE_LIMITED_ERROR: Final[str] = "I'm being rate-limited by Discord right now. Please try again in a little while."

# Signed 16-bit integer (PostgreSQL SMALLINT) bounds used to validate small numeric DB fields.
MIN_SMALLINT: Final[int] = -(1 << 15)
MAX_SMALLINT: Final[int] = (1 << 15) - 1

# Signed 64-bit integer (PostgreSQL BIGINT) bounds used to validate Discord snowflake IDs and numeric DB fields.
MIN_BIGINT: Final[int] = -(1 << 63)
MAX_BIGINT: Final[int] = (1 << 63) - 1

# Common Unicode punctuation and invisible characters used in Discord formatting and mention escaping.
UNICODE_BULLET: Final[str] = "\u2022"
UNICODE_ELLIPSIS: Final[str] = "\u2026"
UNICODE_EM_DASH: Final[str] = "\u2014"
UNICODE_ZERO_WIDTH_SPACE: Final[str] = "\u200b"
