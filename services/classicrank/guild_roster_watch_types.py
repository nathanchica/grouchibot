from dataclasses import dataclass
from datetime import date, datetime

import discord

from domain.guild_roster_watch.models import (
    GuildRosterCaptureResult,
    GuildRosterWatchPassStatus,
    GuildRosterWatchPostStatus,
    UnrecordedGuildRosterWatchPost,
)
from utils.discord import is_transient_discord_http_error


@dataclass(frozen=True, slots=True)
class GuildRosterWatchPostResult:
    """Summary of a single server's daily guild roster watch delivery and completion write."""

    server_id: int
    utc_day: date
    status: GuildRosterWatchPostStatus
    departed_count: int = 0
    missing_guild_count: int = 0
    skipped_guild_count: int = 0
    page_count: int = 0
    messages_sent: int = 0
    recorded: bool = False
    missing_permissions: tuple[str, ...] = ()
    error: Exception | None = None

    @property
    def is_completed(self) -> bool:
        """Returns True when today's server run completed (`POSTED`, `NO_UPDATES`, or `SKIPPED_ALREADY_POSTED`)."""
        return self.status in (
            GuildRosterWatchPostStatus.POSTED,
            GuildRosterWatchPostStatus.NO_UPDATES,
            GuildRosterWatchPostStatus.SKIPPED_ALREADY_POSTED,
        )

    @property
    def needs_record_reconciliation(self) -> bool:
        """Returns True when all Discord pages were sent but the completion DB row was not persisted."""
        return (
            self.status is GuildRosterWatchPostStatus.FAILED_ERROR
            and self.messages_sent > 0
            and self.messages_sent == self.page_count
            and not self.recorded
        )

    @property
    def is_partial_send(self) -> bool:
        """Returns True when some Discord pages were sent without completing or recording the post."""
        return (
            self.messages_sent > 0
            and not self.is_completed
            and not self.recorded
            and not self.needs_record_reconciliation
        )

    @property
    def is_retryable(self) -> bool:
        """Returns True when delivery failed transiently before any Discord page was sent."""
        # Never retry sending once any page has gone out (would duplicate page 1) or on config/permission skips.
        if self.messages_sent != 0:
            return False
        if self.status in (
            GuildRosterWatchPostStatus.FAILED_ERROR,
            GuildRosterWatchPostStatus.DEFERRED_MISSING_SNAPSHOTS,
        ):
            return True
        if self.status is GuildRosterWatchPostStatus.FAILED_SEND:
            if isinstance(self.error, discord.HTTPException):
                return is_transient_discord_http_error(err=self.error)
            return True
        return False


@dataclass(frozen=True, slots=True)
class GuildRosterWatchPassResult:
    """Structured summary produced by one `run_guild_roster_watch_pass` execution."""

    utc_day: date
    started_at: datetime
    status: GuildRosterWatchPassStatus
    capture_result: GuildRosterCaptureResult | None = None
    post_results: tuple[GuildRosterWatchPostResult, ...] = ()
    missing_guild_ids: tuple[int, ...] = ()
    unavailable_guild_ids: tuple[int, ...] = ()
    deferred_guild_ids: tuple[int, ...] = ()
    missing_roster_guild_keys: tuple[str, ...] = ()
    missing_roster_observed_at: tuple[tuple[str, datetime], ...] = ()
    error: Exception | None = None
    finished_at: datetime | None = None
    unrecorded_sent_posts: tuple[UnrecordedGuildRosterWatchPost, ...] = ()

    @property
    def skipped_guild_ids(self) -> tuple[int, ...]:
        """Returns all guild IDs skipped because the guild was missing or temporarily unavailable."""
        return (*self.missing_guild_ids, *self.unavailable_guild_ids)
