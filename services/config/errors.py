from collections.abc import Sequence
from typing import Literal

from services.errors import ServiceError


class ConfigError(ServiceError):
    """Base exception for expected server configuration rule rejections and failures."""


class SelfLockoutError(ConfigError):
    """Raised when a proposed admin role change or reset would revoke the caller's own admin access."""

    def __init__(self) -> None:
        super().__init__("Proposed config change would remove caller's own admin access")


class BlockedRoleSelfLockoutError(ConfigError):
    """Raised when proposed blocked roles include a role currently held by the caller."""

    def __init__(self) -> None:
        super().__init__("Proposed blocked roles would block caller's own access")


class AdminBlockedRoleOverlapError(ConfigError):
    """Raised when proposed admin and blocked roles share one or more role IDs."""

    def __init__(self, *, overlapping_role_ids: Sequence[str]) -> None:
        self.overlapping_role_ids: tuple[str, ...] = tuple(overlapping_role_ids)
        if self.overlapping_role_ids:
            joined = ", ".join(self.overlapping_role_ids)
            message = f"Admin roles and blocked roles cannot overlap ({joined})"
        else:
            message = "Admin roles and blocked roles cannot overlap"
        super().__init__(message)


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


class ConfigSaveError(ConfigError):
    """Raised when persisting a server configuration update fails."""

    def __init__(self, *, action: str, is_db_error: bool) -> None:
        self.action = action
        self.is_db_error = is_db_error
        super().__init__(f"Failed to save server configuration ({action})")
