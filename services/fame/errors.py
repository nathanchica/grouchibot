from collections.abc import Sequence
from typing import Literal

from db.constants import FameSource
from services.errors import ServiceError
from utils.text import UserMessageErrorCode

FameParseReason = Literal[
    "missing_targets",
    "too_many_targets",
    "role_target",
    "mass_mention_target",
    "missing_check_target",
    "multiple_check_targets",
    "invalid_check_usage",
    "invalid_board_usage",
]


class FameError(ServiceError):
    """Base exception for expected fame domain rule rejections."""


class FameGuildOnlyError(FameError):
    """Raised when a fame command is invoked outside of a server."""

    def __init__(self) -> None:
        super().__init__("Fame command requires a guild context")


class FameParseError(FameError):
    """Raised when fame, defame, or fame check mention arguments cannot be parsed."""

    def __init__(
        self,
        *,
        reason: FameParseReason,
        action: str = "raise",
        max_targets: int | None = None,
    ) -> None:
        self.reason = reason
        self.action = action
        self.max_targets = max_targets
        super().__init__(f"Invalid fame mention arguments ({reason})")


class FameMemberNotFoundError(FameError):
    """Raised when a mentioned target user ID cannot be resolved to a server member."""

    def __init__(self, *, user_id: int) -> None:
        self.user_id = user_id
        super().__init__(f"Could not find server member {user_id}")


class InvalidFameMessageError(FameError):
    """Raised when an optional fame quote message fails length or content validation."""

    def __init__(self, *, reason: UserMessageErrorCode, max_length: int) -> None:
        self.reason = reason
        self.max_length = max_length
        super().__init__(f"Invalid fame message ({reason})")


class SelfFameError(FameError):
    """Raised when a user attempts to adjust their own fame."""

    def __init__(self, *, action: str) -> None:
        self.action = action
        super().__init__(f"Cannot {action} own fame")


class BotTargetError(FameError):
    """Raised when a user attempts to adjust fame for a bot or system account."""

    def __init__(self, *, action: str, is_system: bool = False) -> None:
        self.action = action
        self.is_system = is_system
        target_label = "system account" if is_system else "bot"
        super().__init__(f"Cannot {action} fame for a {target_label}")


class AlreadyGaveFameButtonError(FameError):
    """Raised when the original command author clicks Give fame on their own fame card."""

    def __init__(self) -> None:
        super().__init__("Original actor already gave fame for this card")


class DuplicateFameActionError(FameError):
    """Raised when a user repeats a fame action for an already-recorded source."""

    def __init__(self, *, source: FameSource, target_ids: Sequence[str]) -> None:
        self.source = source
        self.target_ids = tuple(target_ids)
        super().__init__(f"Duplicate fame action for source {source.value}")
