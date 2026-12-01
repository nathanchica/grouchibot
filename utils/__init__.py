from utils.checks import command_requires_db, requires_db
from utils.constants import (
    ADMIN_PERMISSION_ERROR,
    CONFIG_LOAD_ERROR,
    DB_UNAVAILABLE_ERROR,
    GENERIC_ERROR,
    GUILD_ONLY_ERROR,
    RATE_LIMITED_ERROR,
)
from utils.documentation import (
    CommandDoc,
    build_command_usage_embed,
    format_command_tree,
    get_bot_mention_label,
)
from utils.duration import MAX_TIMEOUT_SECONDS, MIN_TIMEOUT_SECONDS, parse_timeout_duration
from utils.emoji import (
    emoji_comparison_key,
    extract_reaction_emoji,
    is_single_unicode_emoji,
    normalize_emoji,
    normalize_optional_emoji,
)
from utils.interactions import send_ephemeral_notice
from utils.perms import has_any_role, has_moderate_members_permission, is_server_admin
from utils.text import (
    contains_url_or_invite,
    escape_discord_text,
    format_code_preview,
    normalize_multiline,
    normalize_single_line,
    sanitize_user_message,
    strip_unsafe_chars,
)
from utils.timeouts import format_discord_timestamp, format_timeout_notice, get_expires_at
from utils.user import (
    USER_BOT_CACHE_MAXSIZE,
    USER_BOT_CACHE_TTL_SECONDS,
    clear_user_bot_cache,
    extract_user_id,
    is_bot_or_system_user,
    is_bot_or_unresolvable,
    resolve_guild_member,
    resolve_reaction_author_id,
    resolve_user_id,
)

__all__ = [
    "ADMIN_PERMISSION_ERROR",
    "CONFIG_LOAD_ERROR",
    "DB_UNAVAILABLE_ERROR",
    "GENERIC_ERROR",
    "GUILD_ONLY_ERROR",
    "MAX_TIMEOUT_SECONDS",
    "MIN_TIMEOUT_SECONDS",
    "RATE_LIMITED_ERROR",
    "USER_BOT_CACHE_MAXSIZE",
    "USER_BOT_CACHE_TTL_SECONDS",
    "CommandDoc",
    "build_command_usage_embed",
    "clear_user_bot_cache",
    "command_requires_db",
    "contains_url_or_invite",
    "emoji_comparison_key",
    "escape_discord_text",
    "extract_reaction_emoji",
    "extract_user_id",
    "format_code_preview",
    "format_command_tree",
    "format_discord_timestamp",
    "format_timeout_notice",
    "get_bot_mention_label",
    "get_expires_at",
    "has_any_role",
    "has_moderate_members_permission",
    "is_bot_or_system_user",
    "is_bot_or_unresolvable",
    "is_server_admin",
    "is_single_unicode_emoji",
    "normalize_emoji",
    "normalize_multiline",
    "normalize_optional_emoji",
    "normalize_single_line",
    "parse_timeout_duration",
    "requires_db",
    "resolve_guild_member",
    "resolve_reaction_author_id",
    "resolve_user_id",
    "sanitize_user_message",
    "send_ephemeral_notice",
    "strip_unsafe_chars",
]
