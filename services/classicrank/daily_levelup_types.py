from dataclasses import dataclass
from datetime import date, datetime
from typing import Final

import discord

from domain.daily_levelup.models import (
    DailyHistoryCaptureResult,
    DailyLevelupPassStatus,
    DailyLevelupPostStatus,
    DailyLevelUpRow,
    UnrecordedDailyLevelupPost,
)
from utils.discord import is_transient_discord_http_error

DAILY_LEVELUP_MAX_EMBEDS_PER_MESSAGE: Final[int] = 10


@dataclass(frozen=True, slots=True)
class DailyLevelupPostResult:
    """Summary of a single guild's daily level-up delivery and completion recording pass."""

    server_id: int
    utc_day: date
    status: DailyLevelupPostStatus
    levelup_count: int = 0
    page_count: int = 0
    messages_sent: int = 0
    recorded: bool = False
    missing_permissions: tuple[str, ...] = ()
    error: Exception | None = None
    message_count: int | None = None

    @property
    def is_completed(self) -> bool:
        """Returns True when today's server run completed (`POSTED`, `NO_LEVELUPS`, or `SKIPPED_ALREADY_POSTED`)."""
        return self.status in (
            DailyLevelupPostStatus.POSTED,
            DailyLevelupPostStatus.NO_LEVELUPS,
            DailyLevelupPostStatus.SKIPPED_ALREADY_POSTED,
        )

    @property
    def expected_messages(self) -> int:
        """Returns total Discord messages expected to deliver all rendered announcement pages."""
        if self.message_count is not None:
            return self.message_count
        if self.page_count <= 0:
            return 0
        return (self.page_count + DAILY_LEVELUP_MAX_EMBEDS_PER_MESSAGE - 1) // DAILY_LEVELUP_MAX_EMBEDS_PER_MESSAGE

    @property
    def needs_record_reconciliation(self) -> bool:
        """Returns True when all Discord messages were sent but the completion DB row was not persisted."""
        return (
            self.status is DailyLevelupPostStatus.FAILED_ERROR
            and self.messages_sent > 0
            and self.messages_sent == self.expected_messages
            and not self.recorded
        )

    @property
    def is_retryable(self) -> bool:
        """Returns True when delivery failed transiently before any Discord page was sent."""
        # Never retry sending if at least one page already went out (would duplicate page 1) or on config/perm skips.
        if self.messages_sent != 0:
            return False
        if self.status is DailyLevelupPostStatus.FAILED_ERROR:
            return True
        if self.status is DailyLevelupPostStatus.FAILED_SEND:
            if isinstance(self.error, discord.HTTPException):
                return is_transient_discord_http_error(err=self.error)
            return True
        return False


@dataclass(frozen=True, slots=True)
class RenderedLevelupPage:
    """Single rendered announcement page containing its Discord embed and PNG file attachment."""

    embed: discord.Embed
    file: discord.File


@dataclass(frozen=True, slots=True)
class DailyLevelupPreview:
    """Rendered daily level-up preview payload using today's live rows or labeled sample rows."""

    server_id: int
    utc_day: date
    is_sample: bool
    rows: tuple[DailyLevelUpRow, ...]
    pages: tuple[RenderedLevelupPage, ...]

    @property
    def page_count(self) -> int:
        """Returns the number of rendered announcement pages in this preview."""
        return len(self.pages)

    @property
    def embed(self) -> discord.Embed:
        """Returns the first page's announcement embed for quick single-page inspection."""
        return self.pages[0].embed

    @property
    def file(self) -> discord.File:
        """Returns the first page's rendered PNG attachment for quick single-page inspection."""
        return self.pages[0].file


@dataclass(frozen=True, slots=True)
class DailyLevelupPassResult:
    """Structured summary produced by one `run_daily_levelup_pass` execution."""

    utc_day: date
    started_at: datetime
    status: DailyLevelupPassStatus
    capture_result: DailyHistoryCaptureResult | None = None
    post_results: tuple[DailyLevelupPostResult, ...] = ()
    missing_guild_ids: tuple[int, ...] = ()
    unavailable_guild_ids: tuple[int, ...] = ()
    error: Exception | None = None
    finished_at: datetime | None = None
    unrecorded_sent_posts: tuple[UnrecordedDailyLevelupPost, ...] = ()

    @property
    def skipped_guild_ids(self) -> tuple[int, ...]:
        """Returns all guild IDs skipped because the guild was missing or temporarily unavailable."""
        return (*self.missing_guild_ids, *self.unavailable_guild_ids)
