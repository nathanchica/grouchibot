import asyncio
import logging
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Final, Literal

import discord

from data.classicrank.constants import (
    CLASSICRANK_CHARACTER_NORMALIZED_NAME_MAX_LENGTH,
    CLASSICRANK_DEFAULT_WORLD,
)
from data.classicrank.models import ClassicRankDailyHistoryRecord, DailyLevelupPostRecord
from data.classicrank.mutations import create_classicrank_daily_histories, create_daily_levelup_post
from data.classicrank.queries import (
    get_classicrank_daily_history_for_day,
    get_classicrank_daily_history_in_range,
    get_daily_levelup_post_server_ids,
    get_latest_prior_classicrank_history,
)
from data.classicrank.validators import (
    normalize_classicrank_character_name,
    normalize_classicrank_character_name_key,
    normalize_classicrank_world,
)
from data.common.validators import ensure_utc_datetime
from data.daily_levelup.constants import (
    DEFAULT_DAILY_LEVELUP_MESSAGE,
    DEFAULT_DAILY_LEVELUP_SHOW_STREAKS,
)
from data.daily_levelup.models import ServerDailyLevelupConfig
from data.user_characters.models import UserCharacter
from data.user_characters.queries import get_all_user_characters
from services.classicrank.actions import lookup_classicrank_characters
from services.classicrank.client import ClassicRankClient
from services.classicrank.daily_levelup_types import (
    DAILY_LEVELUP_MAX_EMBEDS_PER_MESSAGE,
)
from services.classicrank.daily_levelup_types import (
    DailyHistoryCaptureResult as DailyHistoryCaptureResult,
)
from services.classicrank.daily_levelup_types import (
    DailyLevelupPostResult as DailyLevelupPostResult,
)
from services.classicrank.daily_levelup_types import (
    DailyLevelupPostStatus as DailyLevelupPostStatus,
)
from services.classicrank.daily_levelup_types import (
    DailyLevelupPreview as DailyLevelupPreview,
)
from services.classicrank.daily_levelup_types import (
    GuildDailyLevelups as GuildDailyLevelups,
)
from services.classicrank.daily_levelup_types import (
    RegisteredCharacterEntry as RegisteredCharacterEntry,
)
from services.classicrank.daily_levelup_types import (
    RenderedLevelupPage as RenderedLevelupPage,
)
from services.classicrank.errors import ClassicRankError, ClassicRankErrorCode
from services.common import get_embed_color, resolve_now
from utils.discord import (
    GuildChannelResolution,
    GuildChannelStatus,
    MessageableChannel,
    resolve_guild_channel,
)
from utils.lock import KeyedAsyncLock
from utils.perms import get_missing_channel_permissions, has_any_role
from utils.user import ResolvedUserProfile, resolve_member_profile
from utils.validation import is_strict_int, require_plain_date, require_positive_int
from views.classicrank.formatting import format_classicrank_source_footer
from views.classicrank.levelup_image import (
    DAILY_LEVELUP_EMBED_TITLE,
    DAILY_LEVELUP_MAX_STREAK_DISPLAY,
    DAILY_LEVELUP_PAGE_SIZE,
    DAILY_LEVELUP_SINGLE_COL_MAX_ROWS,
    DailyLevelUpRow,
    build_daily_levelup_filename,
    build_daily_levelup_image_file,
    resolve_levelup_accent_edge,
)

logger = logging.getLogger(__name__)

# Serialize in-process delivery per (server_id, utc_day) so concurrent passes cannot both send embeds.
DEFAULT_DAILY_LEVELUP_POST_LOCKS: Final[KeyedAsyncLock[tuple[int, date]]] = KeyedAsyncLock()

# Briefly retry post-send completion writes to reduce the window where Discord succeeded but DB blipped.
_POST_RECORD_MAX_ATTEMPTS: Final[int] = 3
_POST_RECORD_RETRY_DELAY_SECONDS: Final[float] = 0.25

DAILY_LEVELUP_REQUIRED_PERMISSIONS: Final[tuple[str, ...]] = (
    "send_messages",
    "embed_links",
    "attach_files",
)
# Track streaks up to 100 consecutive UTC days so the card can distinguish 99 from 99+.
DAILY_LEVELUP_STREAK_CAP: Final[int] = DAILY_LEVELUP_MAX_STREAK_DISPLAY + 1


@dataclass(frozen=True, slots=True)
class _SampleLevelupCharacter:
    """Sample character row used in admin previews when no real level-ups occurred today."""

    name: str
    old_level: int
    new_level: int
    streak_days: int = 0


# Sample rows shown to admins when today has no level-ups or no history exists yet.
_PREVIEW_SAMPLE_CHARACTERS: Final[tuple[_SampleLevelupCharacter, ...]] = (
    _SampleLevelupCharacter(name="SampleHero", old_level=199, new_level=200, streak_days=5),
    _SampleLevelupCharacter(name="SampleMage", old_level=147, new_level=150, streak_days=2),
    _SampleLevelupCharacter(name="SampleThief", old_level=84, new_level=85, streak_days=1),
)


@dataclass(frozen=True, slots=True)
class _EligibleGuildCharacter:
    """Intermediate character-to-member binding eligible for a guild's daily level-up card."""

    user_id: int
    display_name: str
    char_name: str
    char_key: str
    avatar_urls: tuple[str, ...]
    fallback_name: str | None = None


@dataclass(frozen=True, slots=True)
class _DailyLevelupContext:
    """Validated UTC timestamp, target UTC day, and normalized ClassicRank world."""

    curr_time: datetime
    utc_day: date
    world: str


@dataclass(frozen=True, slots=True)
class _PageDeliveryResult:
    """Outcome of sending rendered announcement pages sequentially to a Discord channel."""

    messages_sent: int
    error: Exception | None = None

    @property
    def succeeded(self) -> bool:
        """Returns True when every page delivered without a Discord API failure."""
        return self.error is None


@dataclass(slots=True)
class _DeliveryProgress:
    """Mutable counters tracked across a locked guild delivery pass for accurate error reporting."""

    levelup_count: int = 0
    page_count: int = 0
    message_count: int = 0
    messages_sent: int = 0


def _resolve_target_day(*, curr_time: datetime, utc_day: date | None) -> date:
    """Returns `utc_day` after strict plain-date validation, defaulting to `curr_time`'s UTC date."""
    if utc_day is None:
        return curr_time.date()
    return require_plain_date(value=utc_day, name="utc_day")


def _resolve_daily_levelup_context(
    *,
    curr_time: datetime | None,
    utc_day: date | None,
    world: str,
) -> _DailyLevelupContext:
    """Resolves and validates UTC timestamp, UTC target date, and normalized world."""
    resolved_now = resolve_now(curr_time=curr_time)
    target_day = _resolve_target_day(curr_time=resolved_now, utc_day=utc_day)
    normalized_world = normalize_classicrank_world(world=world)
    return _DailyLevelupContext(
        curr_time=resolved_now,
        utc_day=target_day,
        world=normalized_world,
    )


def _extract_registered_character_entry(*, raw_name: str) -> RegisteredCharacterEntry | None:
    """Returns a `RegisteredCharacterEntry` when `raw_name` fits ClassicRank daily history key limits."""
    cleaned_name = normalize_classicrank_character_name(name=raw_name)
    if cleaned_name is None:
        return None
    char_key = normalize_classicrank_character_name_key(name=cleaned_name)
    if not char_key or len(char_key) > CLASSICRANK_CHARACTER_NORMALIZED_NAME_MAX_LENGTH:
        return None
    return RegisteredCharacterEntry(name=cleaned_name, normalized_key=char_key)


def _deduplicate_character_entries(*, raw_names: Iterable[str]) -> list[RegisteredCharacterEntry]:
    """Normalizes and deduplicates character names by ClassicRank lookup key while preserving order."""
    entries: list[RegisteredCharacterEntry] = []
    seen_keys: set[str] = set()
    for raw_name in raw_names:
        entry = _extract_registered_character_entry(raw_name=raw_name)
        if entry is None or entry.normalized_key in seen_keys:
            continue
        seen_keys.add(entry.normalized_key)
        entries.append(entry)
    return entries


def collect_registered_character_entries(*, rows: Sequence[UserCharacter]) -> list[RegisteredCharacterEntry]:
    """Extracts and deduplicates `RegisteredCharacterEntry` items from registered character rows."""
    return _deduplicate_character_entries(raw_names=(row.name for row in rows))


def collect_registered_character_keys(*, rows: Sequence[UserCharacter]) -> list[str]:
    """Deduplicates registered character rows into normalized ClassicRank daily history lookup keys."""
    return [entry.normalized_key for entry in collect_registered_character_entries(rows=rows)]


def _deduplicate_character_names(*, names: Sequence[str]) -> list[str]:
    """Normalizes and deduplicates raw character names case-insensitively while preserving order."""
    if isinstance(names, str | bytes):
        raise ValueError("character_names must be a sequence of character names")
    return [entry.name for entry in _deduplicate_character_entries(raw_names=names)]


def _log_capture_classicrank_error(
    *,
    err: ClassicRankError,
    world: str,
    total_characters: int,
    persisted_count: int,
    failed_count: int,
) -> None:
    """Logs ClassicRank batch failures during daily history capture at an appropriate severity."""
    log_fn = logger.error if err.code is ClassicRankErrorCode.AUTH_FAILED else logger.warning
    log_fn(
        "Daily ClassicRank history capture encountered %s (%s) for %d character(s): persisted=%d, failed=%d",
        err.code.value,
        world,
        total_characters,
        persisted_count,
        failed_count,
    )


async def capture_daily_character_history(
    *,
    curr_time: datetime | None = None,
    utc_day: date | None = None,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    client: ClassicRankClient | None = None,
    character_names: Sequence[str] | None = None,
) -> DailyHistoryCaptureResult:
    """Force-refreshes registered (or specified) characters from ClassicRank and inserts missing daily history rows."""
    ctx = _resolve_daily_levelup_context(
        curr_time=curr_time,
        utc_day=utc_day,
        world=world,
    )

    if character_names is not None:
        resolved_names = _deduplicate_character_names(names=character_names)
    else:
        # Load every registered character globally so future growth charts stay continuous across all servers.
        registered_rows = await get_all_user_characters()
        resolved_names = [entry.name for entry in collect_registered_character_entries(rows=registered_rows)]

    if not resolved_names:
        return DailyHistoryCaptureResult(
            utc_day=ctx.utc_day,
            recorded_at=ctx.curr_time,
            total_characters=0,
            persisted_count=0,
        )

    # Force a live ClassicRank refresh across bounded character batches; partial outages still return resolved chunks.
    try:
        batch_result = await lookup_classicrank_characters(
            names=resolved_names,
            world=ctx.world,
            force_refresh=True,
            curr_time=ctx.curr_time,
            client=client,
        )
    except ClassicRankError as err:
        _log_capture_classicrank_error(
            err=err,
            world=ctx.world,
            total_characters=len(resolved_names),
            persisted_count=0,
            failed_count=len(resolved_names),
        )
        return DailyHistoryCaptureResult(
            utc_day=ctx.utc_day,
            recorded_at=ctx.curr_time,
            total_characters=len(resolved_names),
            persisted_count=0,
            failed_names=tuple(resolved_names),
            error=err,
        )

    # Partition fresh API snapshots from stale cache fallbacks so cached data from an earlier day
    # is never recorded as today's live snapshot, and stale-fallback characters are still reported as failed.
    fresh_snapshots = []
    stale_names: list[str] = []
    for queried_name, lookup_result in batch_result.results:
        if lookup_result.is_stale:
            stale_names.append(queried_name)
        else:
            fresh_snapshots.append(lookup_result.character)

    failed_names = tuple(dict.fromkeys((*stale_names, *batch_result.failed_names)))

    # Insert only missing (world, normalized_name, utc_day) rows so repeat captures on the same UTC day
    # never overwrite a day-one registration seed or an earlier reset baseline.
    persisted_rows = (
        await create_classicrank_daily_histories(
            snapshots=fresh_snapshots,
            utc_day=ctx.utc_day,
            recorded_at=ctx.curr_time,
        )
        if fresh_snapshots
        else []
    )

    if batch_result.error is not None:
        _log_capture_classicrank_error(
            err=batch_result.error,
            world=ctx.world,
            total_characters=len(resolved_names),
            persisted_count=len(persisted_rows),
            failed_count=len(failed_names),
        )
    else:
        logger.info(
            "Captured daily ClassicRank history for %s (%s): total=%d, persisted=%d, missing=%d, invalid=%d",
            ctx.utc_day.isoformat(),
            ctx.world,
            len(resolved_names),
            len(persisted_rows),
            len(batch_result.missing_names),
            len(batch_result.invalid_names),
        )

    return DailyHistoryCaptureResult(
        utc_day=ctx.utc_day,
        recorded_at=ctx.curr_time,
        total_characters=len(resolved_names),
        persisted_count=len(persisted_rows),
        missing_names=batch_result.missing_names,
        invalid_names=batch_result.invalid_names,
        failed_names=failed_names,
        error=batch_result.error,
    )


def _collect_eligible_guild_characters(
    *,
    guild: discord.Guild,
    allowed_role_ids: Sequence[int],
    registered_rows: Sequence[UserCharacter],
) -> list[_EligibleGuildCharacter]:
    """Filters registered characters to guild members holding at least one configured allowed role."""
    # Cache member lookups and role checks per Discord user so multi-character members are evaluated once.
    member_cache: dict[int, ResolvedUserProfile | None] = {}
    seen_char_keys: set[str] = set()
    eligible: list[_EligibleGuildCharacter] = []

    for row in registered_rows:
        if row.user_id not in member_cache:
            member = guild.get_member(row.user_id)
            if member is None or not has_any_role(user=member, role_ids=allowed_role_ids):
                member_cache[row.user_id] = None
            else:
                member_cache[row.user_id] = resolve_member_profile(member=member, user_id=row.user_id)

        profile = member_cache[row.user_id]
        if profile is None:
            continue

        # Normalize to NFC keys compatible with classicrank_character_daily_history while keeping original casing.
        entry = _extract_registered_character_entry(raw_name=row.name)
        if entry is None or entry.normalized_key in seen_char_keys:
            continue
        seen_char_keys.add(entry.normalized_key)

        eligible.append(
            _EligibleGuildCharacter(
                user_id=row.user_id,
                display_name=profile.display_name,
                char_name=entry.name,
                char_key=entry.normalized_key,
                avatar_urls=profile.avatar_urls,
                fallback_name=profile.username,
            )
        )

    return eligible


def _paginate_levelup_rows(
    *,
    rows: Sequence[DailyLevelUpRow],
    page_size: int = DAILY_LEVELUP_PAGE_SIZE,
) -> tuple[tuple[DailyLevelUpRow, ...], ...]:
    """Splits level-up rows sequentially, filling each card up to `page_size` rows before starting the next card."""
    require_positive_int(value=page_size, name="page_size")
    if not rows:
        return ()

    # Fill each card to capacity before overflowing onto the next page so earlier cards stay full.
    return tuple(tuple(rows[offset : offset + page_size]) for offset in range(0, len(rows), page_size))


def collect_streak_candidate_keys(
    *,
    utc_day: date,
    today_history: Mapping[str, ClassicRankDailyHistoryRecord],
    prior_history: Mapping[str, ClassicRankDailyHistoryRecord],
) -> list[str]:
    """Returns character keys that leveled up on `utc_day` with a consecutive yesterday snapshot."""
    target_day = require_plain_date(value=utc_day, name="utc_day")
    if target_day.toordinal() <= 1:
        return []
    yesterday = target_day - timedelta(days=1)
    candidates: list[str] = []
    for char_key, today_record in today_history.items():
        prior_record = prior_history.get(char_key)
        if prior_record is None:
            continue
        if today_record.utc_day != target_day or prior_record.utc_day != yesterday:
            continue
        if today_record.level > prior_record.level:
            candidates.append(char_key)
    return candidates


async def fetch_daily_levelup_streak_history(
    *,
    normalized_names: Sequence[str],
    utc_day: date,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> dict[str, list[ClassicRankDailyHistoryRecord]]:
    """Loads bounded prior daily snapshots `[utc_day - cap, utc_day - 2]` needed to infer streaks."""
    target_day = require_plain_date(value=utc_day, name="utc_day")
    normalized_world = normalize_classicrank_world(world=world)
    if not normalized_names or target_day.toordinal() <= 2:
        return {}

    start_day = date.fromordinal(max(1, target_day.toordinal() - DAILY_LEVELUP_STREAK_CAP))
    end_day = target_day - timedelta(days=2)
    return await get_classicrank_daily_history_in_range(
        normalized_names=normalized_names,
        start_day=start_day,
        end_day=end_day,
        world=normalized_world,
    )


def compute_character_levelup_streak(
    *,
    utc_day: date,
    today_record: ClassicRankDailyHistoryRecord,
    prior_record: ClassicRankDailyHistoryRecord,
    older_history: Sequence[ClassicRankDailyHistoryRecord] = (),
) -> int:
    """Computes consecutive UTC calendar days of level gains ending on `utc_day`, capped at 100."""
    target_day = require_plain_date(value=utc_day, name="utc_day")
    if today_record.utc_day != target_day or prior_record.utc_day >= target_day:
        return 0
    if today_record.level <= prior_record.level:
        return 0

    # Under strict calendar-day streaks, a missed yesterday snapshot resets the streak to 1.
    if target_day.toordinal() <= 1:
        return 1
    yesterday = target_day - timedelta(days=1)
    if prior_record.utc_day != yesterday:
        return 1

    levels_by_day = {record.utc_day: record.level for record in older_history}
    streak = 1
    current_day = yesterday
    current_level = prior_record.level

    # Walk strictly backward one calendar day at a time while each consecutive day gained at least 1 level.
    while streak < DAILY_LEVELUP_STREAK_CAP and current_day.toordinal() > 1:
        previous_day = current_day - timedelta(days=1)
        previous_level = levels_by_day.get(previous_day)
        if previous_level is None or current_level <= previous_level:
            break
        streak += 1
        current_day = previous_day
        current_level = previous_level

    return streak


async def compute_guild_daily_levelups(
    *,
    guild: discord.Guild,
    config: ServerDailyLevelupConfig,
    utc_day: date | None = None,
    curr_time: datetime | None = None,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    registered_rows: Sequence[UserCharacter] | None = None,
    today_history: Mapping[str, ClassicRankDailyHistoryRecord] | None = None,
    prior_history: Mapping[str, ClassicRankDailyHistoryRecord] | None = None,
    streak_history: Mapping[str, Sequence[ClassicRankDailyHistoryRecord]] | None = None,
) -> GuildDailyLevelups:
    """Computes sorted, paginated level-up entries for a guild between prior and `utc_day` snapshots."""
    ctx = _resolve_daily_levelup_context(
        curr_time=curr_time,
        utc_day=utc_day,
        world=world,
    )
    if config.server_id != guild.id:
        raise ValueError("config.server_id must match guild.id")

    # Daily posting is disabled unless at least one allowlisted role is configured.
    allowed_role_ids = tuple(config.allowed_role_ids)
    if not allowed_role_ids:
        return GuildDailyLevelups(server_id=guild.id, utc_day=ctx.utc_day, rows=(), pages=())

    all_characters = registered_rows if registered_rows is not None else await get_all_user_characters()
    eligible_characters = _collect_eligible_guild_characters(
        guild=guild,
        allowed_role_ids=allowed_role_ids,
        registered_rows=all_characters,
    )
    if not eligible_characters:
        return GuildDailyLevelups(server_id=guild.id, utc_day=ctx.utc_day, rows=(), pages=())

    # Load today's snapshots first; skip the prior-day query when no candidate has a snapshot for today.
    candidate_keys = [entry.char_key for entry in eligible_characters]
    resolved_today = (
        dict(today_history)
        if today_history is not None
        else await get_classicrank_daily_history_for_day(
            normalized_names=candidate_keys,
            utc_day=ctx.utc_day,
            world=ctx.world,
        )
    )
    present_today_keys = [key for key in candidate_keys if key in resolved_today]
    if not present_today_keys:
        return GuildDailyLevelups(server_id=guild.id, utc_day=ctx.utc_day, rows=(), pages=())

    resolved_prior = (
        dict(prior_history)
        if prior_history is not None
        else await get_latest_prior_classicrank_history(
            normalized_names=present_today_keys,
            before_day=ctx.utc_day,
            world=ctx.world,
        )
    )

    # Phase 1: Include only characters with a strictly earlier baseline snapshot whose level increased today.
    matched_entries: list[
        tuple[_EligibleGuildCharacter, ClassicRankDailyHistoryRecord, ClassicRankDailyHistoryRecord]
    ] = []
    oldest_recorded_at: datetime | None = None
    for entry in eligible_characters:
        today_record = resolved_today.get(entry.char_key)
        prior_record = resolved_prior.get(entry.char_key)
        if today_record is None or prior_record is None or prior_record.utc_day >= ctx.utc_day:
            continue
        if today_record.level <= prior_record.level:
            continue
        recorded_at_utc = ensure_utc_datetime(today_record.recorded_at)
        if oldest_recorded_at is None or recorded_at_utc < oldest_recorded_at:
            oldest_recorded_at = recorded_at_utc
        matched_entries.append((entry, today_record, prior_record))

    if not matched_entries:
        return GuildDailyLevelups(server_id=guild.id, utc_day=ctx.utc_day, rows=(), pages=())

    # Phase 2: When streaks are enabled for this server, load bounded prior history only for leveled-up
    # characters that also have a yesterday snapshot.
    show_streaks = config.show_streaks is not False
    resolved_streak_history: Mapping[str, Sequence[ClassicRankDailyHistoryRecord]] = {}
    if show_streaks and streak_history is not None:
        resolved_streak_history = streak_history
    elif show_streaks:
        streak_candidate_keys = collect_streak_candidate_keys(
            utc_day=ctx.utc_day,
            today_history={entry.char_key: today_record for entry, today_record, _ in matched_entries},
            prior_history={entry.char_key: prior_record for entry, _, prior_record in matched_entries},
        )
        if streak_candidate_keys:
            resolved_streak_history = await fetch_daily_levelup_streak_history(
                normalized_names=streak_candidate_keys,
                utc_day=ctx.utc_day,
                world=ctx.world,
            )

    levelup_rows = [
        DailyLevelUpRow(
            user_id=entry.user_id,
            display_name=entry.display_name,
            char_name=entry.char_name,
            old_level=prior_record.level,
            new_level=today_record.level,
            avatar_urls=entry.avatar_urls,
            fallback_name=entry.fallback_name,
            streak_days=(
                compute_character_levelup_streak(
                    utc_day=ctx.utc_day,
                    today_record=today_record,
                    prior_record=prior_record,
                    older_history=resolved_streak_history.get(entry.char_key, ()),
                )
                if show_streaks
                else 0
            ),
        )
        for entry, today_record, prior_record in matched_entries
    ]

    levelup_rows.sort(
        key=lambda row: (-row.new_level, row.display_name.casefold(), row.char_name.casefold()),
    )
    sorted_rows = tuple(levelup_rows)
    return GuildDailyLevelups(
        server_id=guild.id,
        utc_day=ctx.utc_day,
        rows=sorted_rows,
        pages=_paginate_levelup_rows(rows=sorted_rows),
        source_recorded_at=oldest_recorded_at,
    )


def _resolve_daily_levelup_description(*, message: str | None) -> str:
    """Returns trimmed configured announcement copy or the default daily level-up message."""
    if message is not None and message.strip():
        return message.strip()
    return DEFAULT_DAILY_LEVELUP_MESSAGE


def build_daily_levelup_embed(
    *,
    message: str | None,
    embed_color: int,
    image_filename: str,
    source_recorded_at: datetime | None = None,
    include_header: bool = True,
) -> discord.Embed:
    """Builds the Discord embed for one page of a guild daily level-up announcement."""
    if include_header:
        description = _resolve_daily_levelup_description(message=message)
        # Embed footers do not render clickable links, so append ClassicRank attribution to description.
        if source_recorded_at is not None:
            description = (
                f"{description}\n\n{format_classicrank_source_footer(timestamp=source_recorded_at, include_time=False)}"
            )
        embed = discord.Embed(
            title=DAILY_LEVELUP_EMBED_TITLE,
            description=description,
            color=embed_color,
        )
    else:
        # Stacked continuation embeds omit the repeated title/greeting so cards read as one announcement.
        embed = discord.Embed(color=embed_color)

    embed.set_image(url=f"attachment://{image_filename}")
    return embed


async def _render_daily_levelup_pages(
    *,
    guild_id: int,
    pages: Sequence[Sequence[DailyLevelUpRow]],
    message: str | None,
    embed_color: int,
    source_recorded_at: datetime | None = None,
) -> list[RenderedLevelupPage] | None:
    """Renders PNG attachments and embeds for all announcement pages before sending any message."""
    total_pages = len(pages)
    total_rows = sum(len(page_rows) for page_rows in pages)
    # Choose one column mode for the whole announcement so all stacked pages share card width (e.g., 30 + 1).
    columns: Literal[1, 2] = 2 if total_rows > DAILY_LEVELUP_SINGLE_COL_MAX_ROWS else 1
    rendered: list[RenderedLevelupPage] = []

    for page_index, page_rows in enumerate(pages):
        filename = build_daily_levelup_filename(page=page_index)
        accent_edge = resolve_levelup_accent_edge(page=page_index, total_pages=total_pages)
        image_file = await build_daily_levelup_image_file(
            rows=page_rows,
            embed_color=embed_color,
            page=page_index,
            filename=filename,
            columns=columns,
            accent_edge=accent_edge,
        )
        # Abort the entire post if Pillow fails to render a table PNG so we never send an empty card.
        if image_file is None:
            logger.warning(
                "Skipping daily level-up post for server %s: failed to render PNG for page %d/%d",
                guild_id,
                page_index + 1,
                total_pages,
            )
            return None

        embed = build_daily_levelup_embed(
            message=message,
            embed_color=embed_color,
            image_filename=filename,
            source_recorded_at=source_recorded_at,
            include_header=(page_index == 0),
        )
        rendered.append(RenderedLevelupPage(embed=embed, file=image_file))

    return rendered


async def _record_daily_levelup_post_with_retry(
    *,
    server_id: int,
    utc_day: date,
    levelup_count: int,
    posted_at: datetime,
) -> DailyLevelupPostRecord | None:
    """Retries recording a sent daily level-up post briefly so transient DB blips do not leave it unrecorded."""
    for attempt in range(1, _POST_RECORD_MAX_ATTEMPTS + 1):
        try:
            return await create_daily_levelup_post(
                server_id=server_id,
                utc_day=utc_day,
                levelup_count=levelup_count,
                posted_at=posted_at,
            )
        except Exception as err:
            if attempt >= _POST_RECORD_MAX_ATTEMPTS:
                raise
            logger.warning(
                "Attempt %d/%d failed recording daily level-up post for server %s on %s (%s); retrying",
                attempt,
                _POST_RECORD_MAX_ATTEMPTS,
                server_id,
                utc_day.isoformat(),
                err,
            )
            await asyncio.sleep(_POST_RECORD_RETRY_DELAY_SECONDS)
    return None


async def _deliver_rendered_pages(
    *,
    guild_id: int,
    channel_id: int,
    channel: MessageableChannel,
    rendered_pages: Sequence[RenderedLevelupPage],
    progress: _DeliveryProgress,
) -> _PageDeliveryResult:
    """Sends rendered embeds stacked in batches of up to 10 per Discord message."""
    total_batches = math.ceil(len(rendered_pages) / DAILY_LEVELUP_MAX_EMBEDS_PER_MESSAGE)
    for batch_index in range(total_batches):
        start = batch_index * DAILY_LEVELUP_MAX_EMBEDS_PER_MESSAGE
        batch = rendered_pages[start : start + DAILY_LEVELUP_MAX_EMBEDS_PER_MESSAGE]
        try:
            await channel.send(
                embeds=[page.embed for page in batch],
                files=[page.file for page in batch],
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.Forbidden, discord.HTTPException) as err:
            logger.warning(
                "Failed sending daily level-up batch %d/%d for server %s in channel %s (%s)",
                batch_index + 1,
                total_batches,
                guild_id,
                channel_id,
                err,
            )
            return _PageDeliveryResult(messages_sent=progress.messages_sent, error=err)
        # Update shared progress immediately after each send so non-HTTPException failures on later batches
        # never reset messages_sent to 0 and falsely mark a partial multi-batch post as retryable.
        progress.messages_sent += 1
    return _PageDeliveryResult(messages_sent=progress.messages_sent)


def _log_channel_resolution_failure(*, guild_id: int, resolution: GuildChannelResolution) -> None:
    """Logs a contextual warning when resolving a guild's daily level-up target channel fails."""
    if resolution.status is GuildChannelStatus.TRANSIENT_ERROR:
        logger.warning(
            "Failed to resolve daily level-up channel %s for server %s (transient=True): %s",
            resolution.channel_id,
            guild_id,
            resolution.error,
        )
    elif resolution.status is GuildChannelStatus.WRONG_GUILD:
        logger.warning(
            "Skipping daily level-up post for server %s: channel %s does not belong to this server",
            guild_id,
            resolution.channel_id,
        )
    elif resolution.status is GuildChannelStatus.NOT_MESSAGEABLE or (
        resolution.status is GuildChannelStatus.NOT_FOUND and resolution.error is None
    ):
        logger.warning(
            "Skipping daily level-up post for server %s: channel %s is missing or not messageable",
            guild_id,
            resolution.channel_id,
        )
    else:
        logger.warning(
            "Skipping daily level-up post for server %s: failed to resolve channel %s (%s)",
            guild_id,
            resolution.channel_id,
            resolution.error,
        )


async def _post_guild_daily_levelups_locked(
    *,
    guild: discord.Guild,
    config: ServerDailyLevelupConfig,
    ctx: _DailyLevelupContext,
    registered_rows: Sequence[UserCharacter] | None,
    today_history: Mapping[str, ClassicRankDailyHistoryRecord] | None,
    prior_history: Mapping[str, ClassicRankDailyHistoryRecord] | None,
    streak_history: Mapping[str, Sequence[ClassicRankDailyHistoryRecord]] | None,
    progress: _DeliveryProgress,
) -> DailyLevelupPostResult:
    """Executes the locked per-guild daily level-up check, render, Discord send, and DB completion write."""

    def _result(
        *,
        status: DailyLevelupPostStatus,
        recorded: bool = False,
        missing_permissions: tuple[str, ...] = (),
        error: Exception | None = None,
    ) -> DailyLevelupPostResult:
        return DailyLevelupPostResult(
            server_id=guild.id,
            utc_day=ctx.utc_day,
            status=status,
            levelup_count=progress.levelup_count,
            page_count=progress.page_count,
            messages_sent=progress.messages_sent,
            recorded=recorded,
            missing_permissions=missing_permissions,
            error=error,
            message_count=progress.message_count,
        )

    assert config.channel_id is not None

    posted_server_ids = await get_daily_levelup_post_server_ids(utc_day=ctx.utc_day)
    if guild.id in posted_server_ids:
        logger.debug(
            "Skipping daily level-up post for server %s on %s: already posted",
            guild.id,
            ctx.utc_day.isoformat(),
        )
        return _result(status=DailyLevelupPostStatus.SKIPPED_ALREADY_POSTED)

    # Phase 1: Compute eligible members' level-up diff for today against their latest prior snapshot.
    diff = await compute_guild_daily_levelups(
        guild=guild,
        config=config,
        utc_day=ctx.utc_day,
        curr_time=ctx.curr_time,
        world=ctx.world,
        registered_rows=registered_rows,
        today_history=today_history,
        prior_history=prior_history,
        streak_history=streak_history,
    )
    progress.levelup_count = diff.total_count
    progress.page_count = diff.page_count
    progress.message_count = (
        math.ceil(diff.page_count / DAILY_LEVELUP_MAX_EMBEDS_PER_MESSAGE) if diff.page_count > 0 else 0
    )

    # Record a zero-count completion row when nobody leveled up so restarts never re-evaluate today.
    if not diff.rows:
        post_record = await create_daily_levelup_post(
            server_id=guild.id,
            utc_day=ctx.utc_day,
            levelup_count=0,
            posted_at=ctx.curr_time,
        )
        return _result(
            status=DailyLevelupPostStatus.NO_LEVELUPS,
            recorded=post_record is not None,
        )

    # Phase 2: Resolve the configured channel and confirm the bot has send, embed, and file permissions.
    resolution = await resolve_guild_channel(guild=guild, channel_id=config.channel_id)
    channel = resolution.messageable_channel
    if channel is None:
        _log_channel_resolution_failure(guild_id=guild.id, resolution=resolution)
        # Surface transient REST errors (429/5xx) as FAILED_ERROR so the scheduler retries within grace.
        status = (
            DailyLevelupPostStatus.FAILED_ERROR
            if resolution.is_transient_error
            else DailyLevelupPostStatus.SKIPPED_MISSING_CHANNEL
        )
        return _result(status=status, error=resolution.error)

    missing_permissions = get_missing_channel_permissions(
        guild=guild,
        channel=resolution.channel,
        required_permissions=DAILY_LEVELUP_REQUIRED_PERMISSIONS,
    )
    if missing_permissions:
        logger.warning(
            "Skipping daily level-up post for server %s in channel %s: missing permissions (%s)",
            guild.id,
            config.channel_id,
            ", ".join(missing_permissions),
        )
        return _result(
            status=DailyLevelupPostStatus.SKIPPED_MISSING_PERMISSIONS,
            missing_permissions=missing_permissions,
        )

    # Phase 3: Render all page cards upfront before sending, then deliver sequentially and log completion.
    embed_color = await get_embed_color(guild_id=guild.id)
    rendered_pages = await _render_daily_levelup_pages(
        guild_id=guild.id,
        pages=diff.pages,
        message=config.message,
        embed_color=embed_color,
        source_recorded_at=diff.source_recorded_at,
    )
    if rendered_pages is None:
        return _result(status=DailyLevelupPostStatus.FAILED_RENDER)

    delivery = await _deliver_rendered_pages(
        guild_id=guild.id,
        channel_id=config.channel_id,
        channel=channel,
        rendered_pages=rendered_pages,
        progress=progress,
    )
    if not delivery.succeeded:
        return _result(status=DailyLevelupPostStatus.FAILED_SEND, error=delivery.error)

    post_record = await _record_daily_levelup_post_with_retry(
        server_id=guild.id,
        utc_day=ctx.utc_day,
        levelup_count=progress.levelup_count,
        posted_at=ctx.curr_time,
    )
    return _result(
        status=DailyLevelupPostStatus.POSTED,
        recorded=post_record is not None,
    )


async def post_guild_daily_levelups(
    *,
    guild: discord.Guild,
    config: ServerDailyLevelupConfig,
    utc_day: date | None = None,
    curr_time: datetime | None = None,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    registered_rows: Sequence[UserCharacter] | None = None,
    today_history: Mapping[str, ClassicRankDailyHistoryRecord] | None = None,
    prior_history: Mapping[str, ClassicRankDailyHistoryRecord] | None = None,
    streak_history: Mapping[str, Sequence[ClassicRankDailyHistoryRecord]] | None = None,
    locks: KeyedAsyncLock[tuple[int, date]] = DEFAULT_DAILY_LEVELUP_POST_LOCKS,
) -> DailyLevelupPostResult:
    """Computes, renders, delivers, and records daily level-up announcements for one Discord guild."""
    ctx = _resolve_daily_levelup_context(
        curr_time=curr_time,
        utc_day=utc_day,
        world=world,
    )
    if config.server_id != guild.id:
        raise ValueError("config.server_id must match guild.id")

    # Skip incomplete configurations without recording completion so finishing setup within the grace window can post.
    if config.channel_id is None or not config.allowed_role_ids:
        logger.debug("Skipping daily level-up post for server %s: incomplete config", guild.id)
        return DailyLevelupPostResult(
            server_id=guild.id,
            utc_day=ctx.utc_day,
            status=DailyLevelupPostStatus.SKIPPED_INCOMPLETE_CONFIG,
        )

    progress = _DeliveryProgress()
    try:
        # Hold a per-server/per-day in-process lock across the pre-check, Discord send, and DB completion write
        # so overlapping calls cannot both pass the check before the first finishes recording the day's row.
        async with locks.acquire((guild.id, ctx.utc_day)):
            return await _post_guild_daily_levelups_locked(
                guild=guild,
                config=config,
                ctx=ctx,
                registered_rows=registered_rows,
                today_history=today_history,
                prior_history=prior_history,
                streak_history=streak_history,
                progress=progress,
            )
    except Exception as err:
        # Isolate per-server unexpected failures so callers iterating across guilds keep progressing.
        logger.exception("Unexpected error during daily level-up delivery for server %s", guild.id)
        return DailyLevelupPostResult(
            server_id=guild.id,
            utc_day=ctx.utc_day,
            status=DailyLevelupPostStatus.FAILED_ERROR,
            levelup_count=progress.levelup_count,
            page_count=progress.page_count,
            messages_sent=progress.messages_sent,
            error=err,
            message_count=progress.message_count,
        )


def _resolve_positive_member_id(*, member: object) -> int:
    """Validates and extracts the invoking admin's positive Discord user ID."""
    member_id = getattr(member, "id", None)
    if not is_strict_int(member_id):
        raise ValueError("member.id must be a positive integer")
    return require_positive_int(value=member_id, name="member.id")


def _build_sample_levelup_rows(
    *,
    member: object,
    member_id: int,
    show_streaks: bool = DEFAULT_DAILY_LEVELUP_SHOW_STREAKS,
) -> tuple[DailyLevelUpRow, ...]:
    """Generates labeled sample level-up rows using the invoking admin's display name and avatar."""
    profile = resolve_member_profile(member=member, user_id=member_id)
    return tuple(
        DailyLevelUpRow(
            user_id=member_id,
            display_name=profile.display_name,
            char_name=sample.name,
            old_level=sample.old_level,
            new_level=sample.new_level,
            avatar_urls=profile.avatar_urls,
            fallback_name=profile.username,
            streak_days=sample.streak_days if show_streaks else 0,
        )
        for sample in _PREVIEW_SAMPLE_CHARACTERS
    )


async def build_daily_levelup_preview(
    *,
    guild: discord.Guild,
    member: object,
    config: ServerDailyLevelupConfig | None = None,
    utc_day: date | None = None,
    curr_time: datetime | None = None,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    registered_rows: Sequence[UserCharacter] | None = None,
    today_history: Mapping[str, ClassicRankDailyHistoryRecord] | None = None,
    prior_history: Mapping[str, ClassicRankDailyHistoryRecord] | None = None,
    streak_history: Mapping[str, Sequence[ClassicRankDailyHistoryRecord]] | None = None,
) -> DailyLevelupPreview | None:
    """Renders an ephemeral preview using today's live level-up diff or sample rows without recording a post."""
    ctx = _resolve_daily_levelup_context(
        curr_time=curr_time,
        utc_day=utc_day,
        world=world,
    )
    if config is not None and config.server_id != guild.id:
        raise ValueError("config.server_id must match guild.id")
    member_id = _resolve_positive_member_id(member=member)

    # Compute today's live diff read-only when allowed roles are configured; fall back to sample rows if empty.
    diff_rows: tuple[DailyLevelUpRow, ...] = ()
    diff_pages: tuple[tuple[DailyLevelUpRow, ...], ...] = ()
    diff_source_recorded_at: datetime | None = None
    if config is not None and config.allowed_role_ids:
        diff = await compute_guild_daily_levelups(
            guild=guild,
            config=config,
            utc_day=ctx.utc_day,
            curr_time=ctx.curr_time,
            world=ctx.world,
            registered_rows=registered_rows,
            today_history=today_history,
            prior_history=prior_history,
            streak_history=streak_history,
        )
        diff_rows = diff.rows
        diff_pages = diff.pages
        diff_source_recorded_at = diff.source_recorded_at

    if diff_rows:
        is_sample = False
        preview_rows = diff_rows
        preview_pages = diff_pages
    else:
        is_sample = True
        show_streaks = DEFAULT_DAILY_LEVELUP_SHOW_STREAKS if config is None else (config.show_streaks is not False)
        preview_rows = _build_sample_levelup_rows(
            member=member,
            member_id=member_id,
            show_streaks=show_streaks,
        )
        preview_pages = _paginate_levelup_rows(rows=preview_rows)

    embed_color = await get_embed_color(guild_id=guild.id)
    rendered_pages = await _render_daily_levelup_pages(
        guild_id=guild.id,
        pages=preview_pages,
        message=config.message if config is not None else None,
        embed_color=embed_color,
        source_recorded_at=None if is_sample else diff_source_recorded_at,
    )
    if rendered_pages is None:
        return None

    return DailyLevelupPreview(
        server_id=guild.id,
        utc_day=ctx.utc_day,
        is_sample=is_sample,
        rows=preview_rows,
        pages=tuple(rendered_pages),
    )
