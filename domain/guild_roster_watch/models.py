"""Pure frozen DTOs and status enums for guild roster watch capture, diffing, and registration."""

from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum

from domain.classicrank.errors import ClassicRankError, ClassicRankErrorCode
from domain.classicrank.models import ClassicRankGuild
from utils.validation import is_strict_int


class GuildRosterWatchPostStatus(StrEnum):
    """Outcome status for attempting daily guild roster watch delivery in a single Discord server."""

    POSTED = "posted"
    NO_UPDATES = "no_updates"
    DEFERRED_MISSING_SNAPSHOTS = "deferred_missing_snapshots"
    SKIPPED_ALREADY_POSTED = "skipped_already_posted"
    SKIPPED_INCOMPLETE_CONFIG = "skipped_incomplete_config"
    SKIPPED_MISSING_CHANNEL = "skipped_missing_channel"
    SKIPPED_MISSING_PERMISSIONS = "skipped_missing_permissions"
    FAILED_SEND = "failed_send"
    FAILED_ERROR = "failed_error"


class GuildRosterWatchPassStatus(StrEnum):
    """Outcome of a single scheduled daily guild roster watch wake."""

    COMPLETED = "completed"
    SKIPPED_DISABLED = "skipped_disabled"
    SKIPPED_OUTSIDE_GRACE_WINDOW = "skipped_outside_grace_window"
    SKIPPED_DB_UNAVAILABLE = "skipped_db_unavailable"
    SKIPPED_BOT_NOT_READY = "skipped_bot_not_ready"
    RETRY_TRANSIENT_FAILURE = "retry_transient_failure"
    FAILED_ERROR = "failed_error"


@dataclass(frozen=True, slots=True)
class GuildRosterWatchContext:
    """Validated UTC timestamp, target UTC day, and normalized ClassicRank world."""

    curr_time: datetime
    utc_day: date
    world: str


@dataclass(frozen=True, slots=True)
class WatchedGuildTarget:
    """Deduplicated Windia guild target queued for daily ClassicRank roster capture."""

    world: str
    name: str
    normalized_name: str


@dataclass(frozen=True, slots=True)
class GuildRosterCaptureResult:
    """Summary of a deduplicated daily ClassicRank guild roster capture pass."""

    utc_day: date
    captured_at: datetime
    total_guilds: int
    persisted_count: int
    captured_guild_keys: tuple[str, ...] = ()
    missing_guild_keys: tuple[str, ...] = ()
    missing_guild_names: tuple[str, ...] = ()
    invalid_guild_names: tuple[str, ...] = ()
    failed_guild_keys: tuple[str, ...] = ()
    failed_guild_names: tuple[str, ...] = ()
    error: ClassicRankError | None = None

    @property
    def is_complete(self) -> bool:
        """Returns True when every queryable guild completed without auth or transient failures."""
        return self.error is None and not self.failed_guild_keys

    @property
    def is_auth_failure(self) -> bool:
        """Returns True when capture stopped because ClassicRank rejected authentication."""
        return self.error is not None and self.error.code is ClassicRankErrorCode.AUTH_FAILED

    @property
    def is_transient_failure(self) -> bool:
        """Returns True when capture failed temporarily and can be retried within the grace window."""
        if self.is_complete or self.is_auth_failure:
            return False
        if self.error is not None:
            return self.error.is_transient
        return bool(self.failed_guild_keys)


@dataclass(frozen=True, slots=True)
class DepartedGuildMember:
    """Single departed guild member entry ready for announcement formatting."""

    character_name: str
    guild_name: str
    user_id: int | None = None
    user_display_name: str | None = None

    def __post_init__(self) -> None:
        # Guard against booleans (subclass of int) or non-positive snowflakes when a Discord user is linked.
        if self.user_id is not None and (not is_strict_int(self.user_id) or self.user_id <= 0):
            raise ValueError("user_id must be a positive integer or None")


@dataclass(frozen=True, slots=True)
class GuildRosterWatchDiff:
    """Computed departures and missing-guild notices for one Discord server on a UTC day."""

    server_id: int
    utc_day: date
    departures: tuple[DepartedGuildMember, ...] = ()
    missing_guild_names: tuple[str, ...] = ()
    evaluated_guild_names: tuple[str, ...] = ()
    skipped_guild_names: tuple[str, ...] = ()
    source_captured_at: datetime | None = None

    @property
    def departed_count(self) -> int:
        """Returns the total number of departed characters detected for this server."""
        return len(self.departures)

    @property
    def missing_guild_count(self) -> int:
        """Returns the total number of watched guilds that returned 404 today."""
        return len(self.missing_guild_names)

    @property
    def has_updates(self) -> bool:
        """Returns True when at least one departure or 404 guild notice needs to be posted."""
        return bool(self.departures or self.missing_guild_names)


@dataclass(frozen=True, slots=True)
class UnrecordedGuildRosterWatchPost:
    """Full announcement already sent to Discord whose `guild_roster_watch_posts` row still needs recording."""

    server_id: int
    utc_day: date
    departed_count: int
    missing_guild_count: int
    posted_at: datetime


@dataclass(frozen=True, slots=True)
class FoundWatchedGuildRegistration:
    """Pre-validated guild registration matching a verified Windia guild on ClassicRank."""

    guild: ClassicRankGuild
    fetched_at: datetime


@dataclass(frozen=True, slots=True)
class NotFoundWatchedGuildRegistration:
    """Pre-validated guild registration where ClassicRank returned 404, with optional spelling suggestions."""

    query_name: str
    close_matches: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class UnavailableWatchedGuildRegistration:
    """Pre-validated guild registration where ClassicRank could not verify the guild right now."""

    query_name: str
    error_code: ClassicRankErrorCode


type PrepareRegisterWatchedGuildResult = (
    FoundWatchedGuildRegistration | NotFoundWatchedGuildRegistration | UnavailableWatchedGuildRegistration
)
