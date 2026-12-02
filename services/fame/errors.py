from collections.abc import Sequence

from db.constants import FameSource
from services.errors import ServiceError


class FameError(ServiceError):
    """Base exception for expected fame domain rule rejections."""


class FameParseError(FameError):
    """Raised when fame or defame mention arguments cannot be parsed into valid targets."""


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
