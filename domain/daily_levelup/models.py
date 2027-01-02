"""Pure frozen DTOs and status enums for daily level-up history capture and announcements."""

from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum

from domain.classicrank.errors import ClassicRankError
from utils.validation import require_non_negative_int


class DailyLevelupPostStatus(StrEnum):
    """Outcome status for attempting daily level-up delivery in a single Discord server."""

    POSTED = "posted"
    NO_LEVELUPS = "no_levelups"
    SKIPPED_ALREADY_POSTED = "skipped_already_posted"
    SKIPPED_INCOMPLETE_CONFIG = "skipped_incomplete_config"
    SKIPPED_MISSING_CHANNEL = "skipped_missing_channel"
    SKIPPED_MISSING_PERMISSIONS = "skipped_missing_permissions"
    FAILED_RENDER = "failed_render"
    FAILED_SEND = "failed_send"
    FAILED_ERROR = "failed_error"


class DailyLevelupPassStatus(StrEnum):
    """Outcome of a single scheduled daily level-up wake."""

    COMPLETED = "completed"
    SKIPPED_OUTSIDE_GRACE_WINDOW = "skipped_outside_grace_window"
    SKIPPED_DB_UNAVAILABLE = "skipped_db_unavailable"
    SKIPPED_BOT_NOT_READY = "skipped_bot_not_ready"
    RETRY_TRANSIENT_FAILURE = "retry_transient_failure"
    FAILED_ERROR = "failed_error"


@dataclass(frozen=True, slots=True)
class DailyLevelUpRow:
    """Single character level-up entry rendered in a daily reset announcement card."""

    user_id: int
    display_name: str
    char_name: str
    old_level: int
    new_level: int
    avatar_urls: tuple[str, ...] = ()
    fallback_name: str | None = None
    streak_days: int = 0

    def __post_init__(self) -> None:
        require_non_negative_int(value=self.streak_days, name="streak_days")


@dataclass(frozen=True, slots=True)
class RegisteredCharacterEntry:
    """Normalized and deduplicated registered character name paired with its lookup key."""

    name: str
    normalized_key: str


@dataclass(frozen=True, slots=True)
class DailyHistoryCaptureResult:
    """Summary of a daily ClassicRank character history capture pass."""

    utc_day: date
    recorded_at: datetime
    total_characters: int
    persisted_count: int
    missing_names: tuple[str, ...] = ()
    invalid_names: tuple[str, ...] = ()
    failed_names: tuple[str, ...] = ()
    error: ClassicRankError | None = None

    @property
    def is_complete(self) -> bool:
        """Returns True when all queryable characters completed without transient ClassicRank failures."""
        return self.error is None and not self.failed_names

    @property
    def is_transient_failure(self) -> bool:
        """Returns True when the capture failed transiently and should be retried."""
        if self.is_complete:
            return False
        if self.error is not None:
            return self.error.is_transient
        return bool(self.failed_names)


@dataclass(frozen=True, slots=True)
class GuildDailyLevelups:
    """Computed, sorted, and paginated daily level-up entries for a single Discord server."""

    server_id: int
    utc_day: date
    rows: tuple[DailyLevelUpRow, ...]
    pages: tuple[tuple[DailyLevelUpRow, ...], ...]
    source_recorded_at: datetime | None = None

    @property
    def total_count(self) -> int:
        """Returns total number of characters that leveled up in this server."""
        return len(self.rows)

    @property
    def page_count(self) -> int:
        """Returns number of paginated card images required to display `rows`."""
        return len(self.pages)


@dataclass(frozen=True, slots=True)
class UnrecordedDailyLevelupPost:
    """Full announcement already sent to Discord whose `daily_levelup_posts` row still needs recording."""

    server_id: int
    utc_day: date
    levelup_count: int
    posted_at: datetime
