from enum import StrEnum
from typing import Final


class EmbedColor(StrEnum):
    """Supported preset embed colors for server configurations."""

    AQUA = "aqua"
    BLUE = "blue"
    BLURPLE = "blurple"
    GOLD = "gold"
    GREEN = "green"
    ORANGE = "orange"
    PINK = "pink"
    PURPLE = "purple"
    RED = "red"
    TEAL = "teal"
    YELLOW = "yellow"
    GREY = "grey"
    WHITE = "white"
    BLACK = "black"

    @property
    def hex_value(self) -> int:
        """Returns the 24-bit RGB integer value for this embed color."""
        return EMBED_COLOR_VALUES[self]


EMBED_COLOR_VALUES: Final[dict[EmbedColor, int]] = {
    EmbedColor.AQUA: 0x00FFFF,
    EmbedColor.BLUE: 0x3498DB,
    EmbedColor.BLURPLE: 0x5865F2,
    EmbedColor.GOLD: 0xF1C40F,
    EmbedColor.GREEN: 0x2ECC71,
    EmbedColor.ORANGE: 0xE67E22,
    EmbedColor.PINK: 0xEB459F,
    EmbedColor.PURPLE: 0x9B59B6,
    EmbedColor.RED: 0xED4245,
    EmbedColor.TEAL: 0x1ABC9C,
    EmbedColor.YELLOW: 0xFEE75C,
    EmbedColor.GREY: 0x95A5A6,
    EmbedColor.WHITE: 0xFFFFFF,
    EmbedColor.BLACK: 0x000000,
}

DEFAULT_EMBED_COLOR: Final[EmbedColor] = EmbedColor.AQUA


class ServerConfigRoleType(StrEnum):
    """Role assignment types stored in `server_config_roles`."""

    ADMIN = "admin"
    BLOCKED = "blocked"


SERVER_CONFIG_MAX_ADMIN_ROLES: Final[int] = 25
SERVER_CONFIG_MAX_BLOCKED_ROLES: Final[int] = 25

DEFAULT_DAILY_LEVELUP_MESSAGE: Final[str] = "Gz to our guildies who've leveled up"
DAILY_LEVELUP_MESSAGE_MAX_LENGTH: Final[int] = 500
DAILY_LEVELUP_MAX_ALLOWED_ROLES: Final[int] = 25
