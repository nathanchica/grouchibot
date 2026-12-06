from typing import Literal

from services.errors import ServiceError


class ConfigError(ServiceError):
    """Base exception for expected server configuration rule rejections and failures."""


class SelfLockoutError(ConfigError):
    """Raised when a proposed admin role change or reset would revoke the caller's own admin access."""

    def __init__(self) -> None:
        super().__init__("Proposed config change would remove caller's own admin access")


class InvalidEmojiInputError(ConfigError):
    """Raised when an emoji input cannot be parsed or is not from the target server."""

    def __init__(
        self,
        *,
        reason: Literal["unreadable", "invalid_format", "external_emoji"],
        raw_value: str | None = None,
        is_shortcode: bool = False,
    ) -> None:
        self.reason = reason
        self.raw_value = raw_value
        self.is_shortcode = is_shortcode
        super().__init__(f"Invalid emoji input ({reason})")


class SameFameEmojiError(ConfigError):
    """Raised when fame and defame reaction emojis resolve to the same emoji."""

    def __init__(self) -> None:
        super().__init__("fame_emoji_id and defame_emoji_id must be different")


class InvalidPartyDividerRoleError(ConfigError):
    """Raised when a selected party divider role is `@everyone` or at/above the bot's highest role."""

    def __init__(
        self,
        *,
        reason: Literal["everyone_role", "above_bot_role", "bot_member_missing"],
        role_id: str | None = None,
        bot_top_role_id: str | None = None,
        bot_top_role_is_default: bool = False,
    ) -> None:
        self.reason = reason
        self.role_id = role_id
        self.bot_top_role_id = bot_top_role_id
        self.bot_top_role_is_default = bot_top_role_is_default
        super().__init__(f"Invalid party divider role ({reason})")


class ConfigSaveError(ConfigError):
    """Raised when persisting a server configuration update fails."""

    def __init__(self, *, action: str, is_db_error: bool) -> None:
        self.action = action
        self.is_db_error = is_db_error
        super().__init__(f"Failed to save server configuration ({action})")
