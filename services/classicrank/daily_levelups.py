import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import Final, Protocol, cast

import discord

from data.classicrank.constants import (
    CLASSICRANK_CHARACTER_NORMALIZED_NAME_MAX_LENGTH,
    CLASSICRANK_DEFAULT_WORLD,
)
from data.classicrank.models import ClassicRankDailyHistoryRecord
from data.classicrank.mutations import create_classicrank_daily_histories, create_daily_levelup_post
from data.classicrank.queries import (
    get_classicrank_daily_history_for_day,
    get_daily_levelup_post_server_ids,
    get_latest_prior_classicrank_history,
)
from data.classicrank.validators import (
    normalize_classicrank_character_name,
    normalize_classicrank_character_name_key,
    normalize_classicrank_world,
)
from data.daily_levelup.constants import DEFAULT_DAILY_LEVELUP_MESSAGE
from data.daily_levelup.models import ServerDailyLevelupConfig
from data.user_characters.models import UserCharacter
from data.user_characters.queries import get_all_user_characters
from services.classicrank.actions import lookup_classicrank_characters
from services.classicrank.client import ClassicRankClient
from services.classicrank.errors import ClassicRankError, ClassicRankErrorCode
from services.common import get_embed_color, resolve_now
from utils.avatars import resolve_avatar_urls
from utils.lock import KeyedAsyncLock
from utils.perms import has_any_role
from views.classicrank.levelup_image import (
    DAILY_LEVELUP_EMBED_TITLE,
    DAILY_LEVELUP_PAGE_SIZE,
    DailyLevelUpRow,
    build_daily_levelup_filename,
    build_daily_levelup_image_file,
)

logger = logging.getLogger(__name__)

# Serialize in-process delivery per (server_id, utc_day) so concurrent passes cannot both send embeds.
DEFAULT_DAILY_LEVELUP_POST_LOCKS: Final[KeyedAsyncLock[tuple[int, date]]] = KeyedAsyncLock()

# Sample rows shown to admins when today has no level-ups or no history exists yet.
_PREVIEW_SAMPLE_CHARACTERS: Final[tuple[tuple[str, int, int], ...]] = (
    ("SampleHero", 199, 200),
    ("SampleMage", 147, 150),
    ("SampleThief", 84, 85),
)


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


@dataclass(frozen=True, slots=True)
class GuildDailyLevelups:
    """Computed, sorted, and paginated daily level-up entries for a single Discord server."""

    server_id: int
    utc_day: date
    rows: tuple[DailyLevelUpRow, ...]
    pages: tuple[tuple[DailyLevelUpRow, ...], ...]

    @property
    def total_count(self) -> int:
        """Returns total number of characters that leveled up in this server."""
        return len(self.rows)

    @property
    def page_count(self) -> int:
        """Returns number of paginated card images required to display `rows`."""
        return len(self.pages)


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

    @property
    def is_completed(self) -> bool:
        """Returns True when today's server run completed (`POSTED`, `NO_LEVELUPS`, or `SKIPPED_ALREADY_POSTED`)."""
        return self.status in (
            DailyLevelupPostStatus.POSTED,
            DailyLevelupPostStatus.NO_LEVELUPS,
            DailyLevelupPostStatus.SKIPPED_ALREADY_POSTED,
        )


@dataclass(frozen=True, slots=True)
class DailyLevelupPreview:
    """Rendered daily level-up preview payload using today's live rows or labeled sample rows."""

    server_id: int
    utc_day: date
    is_sample: bool
    rows: tuple[DailyLevelUpRow, ...]
    pages: tuple[tuple[discord.Embed, discord.File], ...]

    @property
    def page_count(self) -> int:
        """Returns the number of rendered announcement pages in this preview."""
        return len(self.pages)

    @property
    def embed(self) -> discord.Embed:
        """Returns the first page's announcement embed for quick single-page inspection."""
        return self.pages[0][0]

    @property
    def file(self) -> discord.File:
        """Returns the first page's rendered PNG attachment for quick single-page inspection."""
        return self.pages[0][1]


@dataclass(frozen=True, slots=True)
class _EligibleGuildCharacter:
    """Intermediate character-to-member binding eligible for a guild's daily level-up card."""

    user_id: int
    display_name: str
    char_name: str
    char_key: str
    avatar_urls: tuple[str, ...]


def _resolve_target_day(*, curr_time: datetime, utc_day: date | None) -> date:
    """Returns `utc_day` after strict plain-date validation, defaulting to `curr_time`'s UTC date."""
    if utc_day is None:
        return curr_time.date()
    if isinstance(utc_day, datetime) or not isinstance(utc_day, date):
        raise ValueError("utc_day must be a date (not a datetime)")
    return utc_day


def _resolve_daily_levelup_context(
    *,
    curr_time: datetime | None,
    utc_day: date | None,
    world: str,
) -> tuple[datetime, date, str]:
    """Resolves and validates UTC timestamp, UTC target date, and normalized world."""
    resolved_now = resolve_now(curr_time=curr_time)
    target_day = _resolve_target_day(curr_time=resolved_now, utc_day=utc_day)
    normalized_world = normalize_classicrank_world(world=world)
    return resolved_now, target_day, normalized_world


def _extract_registered_character_pair(*, raw_name: str) -> tuple[str, str] | None:
    """Returns `(trimmed_name, normalized_key)` when `raw_name` fits ClassicRank daily history key limits."""
    cleaned_name = normalize_classicrank_character_name(name=raw_name)
    if cleaned_name is None:
        return None
    char_key = normalize_classicrank_character_name_key(name=cleaned_name)
    if not char_key or len(char_key) > CLASSICRANK_CHARACTER_NORMALIZED_NAME_MAX_LENGTH:
        return None
    return cleaned_name, char_key


def collect_registered_character_entries(*, rows: Sequence[UserCharacter]) -> list[tuple[str, str]]:
    """Extracts and deduplicates `(trimmed_name, normalized_key)` pairs from registered character rows."""
    entries: list[tuple[str, str]] = []
    seen_keys: set[str] = set()
    for row in rows:
        parsed = _extract_registered_character_pair(raw_name=row.name)
        if parsed is None:
            continue
        cleaned_name, char_key = parsed
        if char_key in seen_keys:
            continue
        seen_keys.add(char_key)
        entries.append((cleaned_name, char_key))
    return entries


def collect_registered_character_keys(*, rows: Sequence[UserCharacter]) -> list[str]:
    """Deduplicates registered character rows into normalized ClassicRank daily history lookup keys."""
    return [char_key for _, char_key in collect_registered_character_entries(rows=rows)]


def _deduplicate_character_names(*, names: Sequence[str]) -> list[str]:
    """Normalizes and deduplicates raw character names case-insensitively while preserving order."""
    if isinstance(names, str | bytes) or not isinstance(names, Sequence):
        raise ValueError("character_names must be a sequence of character names")
    deduped: list[str] = []
    seen_keys: set[str] = set()
    for raw_name in names:
        parsed = _extract_registered_character_pair(raw_name=raw_name)
        if parsed is None:
            continue
        cleaned_name, char_key = parsed
        if char_key in seen_keys:
            continue
        seen_keys.add(char_key)
        deduped.append(cleaned_name)
    return deduped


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
    resolved_now, target_day, normalized_world = _resolve_daily_levelup_context(
        curr_time=curr_time,
        utc_day=utc_day,
        world=world,
    )

    if character_names is not None:
        resolved_names = _deduplicate_character_names(names=character_names)
    else:
        # Load every registered character globally so future growth charts stay continuous across all servers.
        registered_rows = await get_all_user_characters()
        resolved_names = [name for name, _ in collect_registered_character_entries(rows=registered_rows)]

    if not resolved_names:
        return DailyHistoryCaptureResult(
            utc_day=target_day,
            recorded_at=resolved_now,
            total_characters=0,
            persisted_count=0,
        )

    # Force a live ClassicRank refresh across 20-character batches; partial outages still return resolved chunks.
    try:
        batch_result = await lookup_classicrank_characters(
            names=resolved_names,
            world=normalized_world,
            force_refresh=True,
            curr_time=resolved_now,
            client=client,
        )
    except ClassicRankError as err:
        _log_capture_classicrank_error(
            err=err,
            world=normalized_world,
            total_characters=len(resolved_names),
            persisted_count=0,
            failed_count=len(resolved_names),
        )
        return DailyHistoryCaptureResult(
            utc_day=target_day,
            recorded_at=resolved_now,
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
            utc_day=target_day,
            recorded_at=resolved_now,
        )
        if fresh_snapshots
        else []
    )

    if batch_result.error is not None:
        _log_capture_classicrank_error(
            err=batch_result.error,
            world=normalized_world,
            total_characters=len(resolved_names),
            persisted_count=len(persisted_rows),
            failed_count=len(failed_names),
        )
    else:
        logger.info(
            "Captured daily ClassicRank history for %s (%s): total=%d, persisted=%d, missing=%d, invalid=%d",
            target_day.isoformat(),
            normalized_world,
            len(resolved_names),
            len(persisted_rows),
            len(batch_result.missing_names),
            len(batch_result.invalid_names),
        )

    return DailyHistoryCaptureResult(
        utc_day=target_day,
        recorded_at=resolved_now,
        total_characters=len(resolved_names),
        persisted_count=len(persisted_rows),
        missing_names=batch_result.missing_names,
        invalid_names=batch_result.invalid_names,
        failed_names=failed_names,
        error=batch_result.error,
    )


def _resolve_member_profile_fields(*, member: object, user_id: int) -> tuple[str, tuple[str, ...]]:
    """Extracts a non-empty display name and ordered avatar URLs for a guild member."""
    raw_display = getattr(member, "display_name", None)
    raw_username = getattr(member, "name", None)
    display_name = ""
    for candidate in (raw_display, raw_username):
        if isinstance(candidate, str) and candidate.strip():
            display_name = candidate.strip()
            break
    if not display_name:
        display_name = f"User {user_id}"
    return display_name, resolve_avatar_urls(member=member)


def _collect_eligible_guild_characters(
    *,
    guild: discord.Guild,
    allowed_role_ids: Sequence[int],
    registered_rows: Sequence[UserCharacter],
) -> list[_EligibleGuildCharacter]:
    """Filters registered characters to guild members holding at least one configured allowed role."""
    # Cache member lookups and role checks per Discord user so multi-character members are evaluated once.
    member_cache: dict[int, tuple[str, tuple[str, ...]] | None] = {}
    seen_char_keys: set[str] = set()
    eligible: list[_EligibleGuildCharacter] = []

    for row in registered_rows:
        if row.user_id not in member_cache:
            member = guild.get_member(row.user_id)
            if member is None or not has_any_role(user=member, role_ids=allowed_role_ids):
                member_cache[row.user_id] = None
            else:
                member_cache[row.user_id] = _resolve_member_profile_fields(member=member, user_id=row.user_id)

        profile_fields = member_cache[row.user_id]
        if profile_fields is None:
            continue

        # Normalize to NFC keys compatible with classicrank_character_daily_history while keeping original casing.
        parsed = _extract_registered_character_pair(raw_name=row.name)
        if parsed is None:
            continue
        cleaned_name, char_key = parsed
        if char_key in seen_char_keys:
            continue
        seen_char_keys.add(char_key)

        display_name, avatar_urls = profile_fields
        eligible.append(
            _EligibleGuildCharacter(
                user_id=row.user_id,
                display_name=display_name,
                char_name=cleaned_name,
                char_key=char_key,
                avatar_urls=avatar_urls,
            )
        )

    return eligible


def _paginate_levelup_rows(
    *,
    rows: Sequence[DailyLevelUpRow],
    page_size: int = DAILY_LEVELUP_PAGE_SIZE,
) -> tuple[tuple[DailyLevelUpRow, ...], ...]:
    """Splits level-up rows into fixed-size pages (`page_size` rows per announcement image)."""
    if page_size <= 0:
        raise ValueError("page_size must be positive")
    if not rows:
        return ()
    return tuple(tuple(rows[start : start + page_size]) for start in range(0, len(rows), page_size))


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
) -> GuildDailyLevelups:
    """Computes sorted, paginated level-up entries for a guild between prior and `utc_day` snapshots."""
    _, target_day, normalized_world = _resolve_daily_levelup_context(
        curr_time=curr_time,
        utc_day=utc_day,
        world=world,
    )
    if config.server_id != guild.id:
        raise ValueError("config.server_id must match guild.id")

    # Daily posting is disabled unless at least one allowlisted role is configured.
    allowed_role_ids = tuple(config.allowed_role_ids)
    if not allowed_role_ids:
        return GuildDailyLevelups(server_id=guild.id, utc_day=target_day, rows=(), pages=())

    all_characters = registered_rows if registered_rows is not None else await get_all_user_characters()
    eligible_characters = _collect_eligible_guild_characters(
        guild=guild,
        allowed_role_ids=allowed_role_ids,
        registered_rows=all_characters,
    )
    if not eligible_characters:
        return GuildDailyLevelups(server_id=guild.id, utc_day=target_day, rows=(), pages=())

    # Load today's snapshots first; skip the prior-day query when no candidate has a snapshot for today.
    candidate_keys = [entry.char_key for entry in eligible_characters]
    resolved_today = (
        dict(today_history)
        if today_history is not None
        else await get_classicrank_daily_history_for_day(
            normalized_names=candidate_keys,
            utc_day=target_day,
            world=normalized_world,
        )
    )
    present_today_keys = [key for key in candidate_keys if key in resolved_today]
    if not present_today_keys:
        return GuildDailyLevelups(server_id=guild.id, utc_day=target_day, rows=(), pages=())

    resolved_prior = (
        dict(prior_history)
        if prior_history is not None
        else await get_latest_prior_classicrank_history(
            normalized_names=present_today_keys,
            before_day=target_day,
            world=normalized_world,
        )
    )

    # Include only characters with a strictly earlier baseline snapshot whose level increased today.
    levelup_rows: list[DailyLevelUpRow] = []
    for entry in eligible_characters:
        today_record = resolved_today.get(entry.char_key)
        prior_record = resolved_prior.get(entry.char_key)
        if today_record is None or prior_record is None or prior_record.utc_day >= target_day:
            continue
        if today_record.level <= prior_record.level:
            continue
        levelup_rows.append(
            DailyLevelUpRow(
                user_id=entry.user_id,
                display_name=entry.display_name,
                char_name=entry.char_name,
                old_level=prior_record.level,
                new_level=today_record.level,
                avatar_urls=entry.avatar_urls,
            )
        )

    levelup_rows.sort(
        key=lambda row: (-row.new_level, row.display_name.casefold(), row.char_name.casefold()),
    )
    sorted_rows = tuple(levelup_rows)
    return GuildDailyLevelups(
        server_id=guild.id,
        utc_day=target_day,
        rows=sorted_rows,
        pages=_paginate_levelup_rows(rows=sorted_rows),
    )


def _is_thread_channel(*, channel: object) -> bool:
    """Returns True when `channel` represents a Discord thread rather than a base guild channel."""
    if isinstance(channel, discord.Thread):
        return True
    return getattr(channel, "type", None) in (
        discord.ChannelType.public_thread,
        discord.ChannelType.private_thread,
        discord.ChannelType.news_thread,
    )


def _get_missing_channel_permissions(*, guild: discord.Guild, channel: object) -> tuple[str, ...]:
    """Returns required Discord permission names missing for the bot in `channel`."""
    bot_member = getattr(guild, "me", None) or getattr(getattr(channel, "guild", None), "me", None)
    permissions_for = getattr(channel, "permissions_for", None)
    if bot_member is None or not callable(permissions_for):
        return ()

    perms = permissions_for(bot_member)
    if getattr(perms, "administrator", None) is True:
        return ()

    send_permission = "send_messages_in_threads" if _is_thread_channel(channel=channel) else "send_messages"
    required_permissions = (send_permission, "embed_links", "attach_files")
    return tuple(perm for perm in required_permissions if getattr(perms, perm, None) is False)


class _MessageableChannel(Protocol):
    """Minimal protocol for a Discord channel capable of sending an embed with a file attachment."""

    async def send(self, *, embed: discord.Embed, file: discord.File) -> object: ...


def _channel_belongs_to_guild(*, channel: object, guild_id: int) -> bool:
    """Returns False when a resolved channel is private or explicitly reports a different guild ID."""
    if isinstance(channel, discord.abc.PrivateChannel):
        return False

    for raw_guild_id in (
        getattr(channel, "guild_id", None),
        getattr(getattr(channel, "guild", None), "id", None),
    ):
        if isinstance(raw_guild_id, int) and not isinstance(raw_guild_id, bool) and raw_guild_id != guild_id:
            return False
    return True


async def _resolve_guild_channel(*, guild: discord.Guild, channel_id: int) -> _MessageableChannel | None:
    """Resolves a target channel from cache or REST API, returning `None` if inaccessible or missing."""
    # Prefer get_channel_or_thread so cached Discord threads do not fall through to a REST fetch.
    get_channel_or_thread = getattr(guild, "get_channel_or_thread", None)
    channel = get_channel_or_thread(channel_id) if callable(get_channel_or_thread) else guild.get_channel(channel_id)
    if channel is None:
        try:
            channel = await guild.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException, discord.InvalidData) as err:
            logger.warning(
                "Skipping daily level-up post for server %s: failed to resolve channel %s (%s)",
                guild.id,
                channel_id,
                err,
            )
            return None

    if channel is None or not callable(getattr(channel, "send", None)):
        logger.warning(
            "Skipping daily level-up post for server %s: channel %s is missing or not messageable",
            guild.id,
            channel_id,
        )
        return None

    # Reject channels belonging to another guild (or private channels) even if returned by a wrapper or cache.
    if not _channel_belongs_to_guild(channel=channel, guild_id=guild.id):
        logger.warning(
            "Skipping daily level-up post for server %s: channel %s does not belong to this server",
            guild.id,
            channel_id,
        )
        return None
    return cast(_MessageableChannel, channel)


def _resolve_daily_levelup_description(*, message: str | None) -> str:
    """Returns trimmed configured announcement copy or the default daily level-up message."""
    if isinstance(message, str) and message.strip():
        return message.strip()
    return DEFAULT_DAILY_LEVELUP_MESSAGE


def build_daily_levelup_embed(
    *,
    message: str | None,
    embed_color: int,
    image_filename: str,
    page: int = 0,
    total_pages: int = 1,
) -> discord.Embed:
    """Builds the Discord embed for one page of a guild daily level-up announcement."""
    if total_pages < 1:
        raise ValueError("total_pages must be positive")
    if page < 0 or page >= total_pages:
        raise ValueError("page must satisfy 0 <= page < total_pages")

    embed = discord.Embed(
        title=DAILY_LEVELUP_EMBED_TITLE,
        description=_resolve_daily_levelup_description(message=message),
        color=embed_color,
    )
    embed.set_image(url=f"attachment://{image_filename}")
    if total_pages > 1:
        embed.set_footer(text=f"Page {page + 1}/{total_pages}")
    return embed


async def _render_daily_levelup_pages(
    *,
    guild_id: int,
    pages: Sequence[Sequence[DailyLevelUpRow]],
    message: str | None,
    embed_color: int,
) -> list[tuple[discord.Embed, discord.File]] | None:
    """Renders PNG attachments and embeds for all announcement pages before sending any message."""
    total_pages = len(pages)
    rendered: list[tuple[discord.Embed, discord.File]] = []

    for page_index, page_rows in enumerate(pages):
        filename = build_daily_levelup_filename(page=page_index)
        image_file = await build_daily_levelup_image_file(
            rows=page_rows,
            embed_color=embed_color,
            page=page_index,
            filename=filename,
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
            page=page_index,
            total_pages=total_pages,
        )
        rendered.append((embed, image_file))

    return rendered


async def _deliver_rendered_pages(
    *,
    guild_id: int,
    channel_id: int,
    channel: _MessageableChannel,
    rendered_pages: Sequence[tuple[discord.Embed, discord.File]],
) -> tuple[int, Exception | None]:
    """Sends rendered embeds sequentially to `channel`, stopping on first Discord delivery failure."""
    messages_sent = 0
    total_pages = len(rendered_pages)
    for page_number, (embed, image_file) in enumerate(rendered_pages, start=1):
        try:
            await channel.send(embed=embed, file=image_file)
        except (discord.Forbidden, discord.HTTPException) as err:
            logger.warning(
                "Failed sending daily level-up page %d/%d for server %s in channel %s (%s)",
                page_number,
                total_pages,
                guild_id,
                channel_id,
                err,
            )
            return messages_sent, err
        messages_sent += 1
    return messages_sent, None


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
    locks: KeyedAsyncLock[tuple[int, date]] = DEFAULT_DAILY_LEVELUP_POST_LOCKS,
) -> DailyLevelupPostResult:
    """Computes, renders, delivers, and records daily level-up announcements for one Discord guild."""
    resolved_now, target_day, normalized_world = _resolve_daily_levelup_context(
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
            utc_day=target_day,
            status=DailyLevelupPostStatus.SKIPPED_INCOMPLETE_CONFIG,
        )

    levelup_count = 0
    page_count = 0
    messages_sent = 0

    try:
        # Hold a per-server/per-day in-process lock across the pre-check, Discord send, and DB completion write
        # so overlapping calls cannot both pass the check before the first finishes recording the day's row.
        async with locks.acquire((guild.id, target_day)):
            posted_server_ids = await get_daily_levelup_post_server_ids(utc_day=target_day)
            if guild.id in posted_server_ids:
                logger.debug(
                    "Skipping daily level-up post for server %s on %s: already posted",
                    guild.id,
                    target_day.isoformat(),
                )
                return DailyLevelupPostResult(
                    server_id=guild.id,
                    utc_day=target_day,
                    status=DailyLevelupPostStatus.SKIPPED_ALREADY_POSTED,
                )

            # Phase 1: Compute eligible members' level-up diff for today against their latest prior snapshot.
            diff = await compute_guild_daily_levelups(
                guild=guild,
                config=config,
                utc_day=target_day,
                curr_time=resolved_now,
                world=normalized_world,
                registered_rows=registered_rows,
                today_history=today_history,
                prior_history=prior_history,
            )
            levelup_count = diff.total_count
            page_count = diff.page_count

            # Record a zero-count completion row when nobody leveled up so restarts never re-evaluate today.
            if not diff.rows:
                post_record = await create_daily_levelup_post(
                    server_id=guild.id,
                    utc_day=target_day,
                    levelup_count=0,
                    posted_at=resolved_now,
                )
                return DailyLevelupPostResult(
                    server_id=guild.id,
                    utc_day=target_day,
                    status=DailyLevelupPostStatus.NO_LEVELUPS,
                    levelup_count=0,
                    page_count=0,
                    messages_sent=0,
                    recorded=post_record is not None,
                )

            # Phase 2: Resolve the configured channel and confirm the bot has send, embed, and file permissions.
            channel = await _resolve_guild_channel(guild=guild, channel_id=config.channel_id)
            if channel is None:
                return DailyLevelupPostResult(
                    server_id=guild.id,
                    utc_day=target_day,
                    status=DailyLevelupPostStatus.SKIPPED_MISSING_CHANNEL,
                    levelup_count=levelup_count,
                    page_count=page_count,
                )

            missing_permissions = _get_missing_channel_permissions(guild=guild, channel=channel)
            if missing_permissions:
                logger.warning(
                    "Skipping daily level-up post for server %s in channel %s: missing permissions (%s)",
                    guild.id,
                    config.channel_id,
                    ", ".join(missing_permissions),
                )
                return DailyLevelupPostResult(
                    server_id=guild.id,
                    utc_day=target_day,
                    status=DailyLevelupPostStatus.SKIPPED_MISSING_PERMISSIONS,
                    levelup_count=levelup_count,
                    page_count=page_count,
                    missing_permissions=missing_permissions,
                )

            # Phase 3: Render all page cards upfront before sending, then deliver sequentially and log completion.
            embed_color = await get_embed_color(guild_id=guild.id)
            rendered_pages = await _render_daily_levelup_pages(
                guild_id=guild.id,
                pages=diff.pages,
                message=config.message,
                embed_color=embed_color,
            )
            if rendered_pages is None:
                return DailyLevelupPostResult(
                    server_id=guild.id,
                    utc_day=target_day,
                    status=DailyLevelupPostStatus.FAILED_RENDER,
                    levelup_count=levelup_count,
                    page_count=page_count,
                )

            messages_sent, send_error = await _deliver_rendered_pages(
                guild_id=guild.id,
                channel_id=config.channel_id,
                channel=channel,
                rendered_pages=rendered_pages,
            )
            if send_error is not None:
                return DailyLevelupPostResult(
                    server_id=guild.id,
                    utc_day=target_day,
                    status=DailyLevelupPostStatus.FAILED_SEND,
                    levelup_count=levelup_count,
                    page_count=page_count,
                    messages_sent=messages_sent,
                    error=send_error,
                )

            post_record = await create_daily_levelup_post(
                server_id=guild.id,
                utc_day=target_day,
                levelup_count=levelup_count,
                posted_at=resolved_now,
            )
            return DailyLevelupPostResult(
                server_id=guild.id,
                utc_day=target_day,
                status=DailyLevelupPostStatus.POSTED,
                levelup_count=levelup_count,
                page_count=page_count,
                messages_sent=messages_sent,
                recorded=post_record is not None,
            )
    except Exception as err:
        # Isolate per-server unexpected failures so callers iterating across guilds keep progressing.
        logger.exception("Unexpected error during daily level-up delivery for server %s", guild.id)
        return DailyLevelupPostResult(
            server_id=guild.id,
            utc_day=target_day,
            status=DailyLevelupPostStatus.FAILED_ERROR,
            levelup_count=levelup_count,
            page_count=page_count,
            messages_sent=messages_sent,
            error=err,
        )


def _resolve_positive_member_id(*, member: object) -> int:
    """Validates and extracts the invoking admin's positive Discord user ID."""
    member_id = getattr(member, "id", None)
    if isinstance(member_id, bool) or not isinstance(member_id, int) or member_id <= 0:
        raise ValueError("member.id must be a positive integer")
    return member_id


def _build_sample_levelup_rows(*, member: object, member_id: int) -> tuple[DailyLevelUpRow, ...]:
    """Generates labeled sample level-up rows using the invoking admin's display name and avatar."""
    display_name, avatar_urls = _resolve_member_profile_fields(member=member, user_id=member_id)
    return tuple(
        DailyLevelUpRow(
            user_id=member_id,
            display_name=display_name,
            char_name=sample_char_name,
            old_level=old_level,
            new_level=new_level,
            avatar_urls=avatar_urls,
        )
        for sample_char_name, old_level, new_level in _PREVIEW_SAMPLE_CHARACTERS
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
) -> DailyLevelupPreview | None:
    """Renders an ephemeral preview using today's live level-up diff or sample rows without recording a post."""
    resolved_now, target_day, normalized_world = _resolve_daily_levelup_context(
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
    if config is not None and config.allowed_role_ids:
        diff = await compute_guild_daily_levelups(
            guild=guild,
            config=config,
            utc_day=target_day,
            curr_time=resolved_now,
            world=normalized_world,
            registered_rows=registered_rows,
            today_history=today_history,
            prior_history=prior_history,
        )
        diff_rows = diff.rows
        diff_pages = diff.pages

    if diff_rows:
        is_sample = False
        preview_rows = diff_rows
        preview_pages = diff_pages
    else:
        is_sample = True
        preview_rows = _build_sample_levelup_rows(member=member, member_id=member_id)
        preview_pages = _paginate_levelup_rows(rows=preview_rows)

    embed_color = await get_embed_color(guild_id=guild.id)
    rendered_pages = await _render_daily_levelup_pages(
        guild_id=guild.id,
        pages=preview_pages,
        message=config.message if config is not None else None,
        embed_color=embed_color,
    )
    if rendered_pages is None:
        return None

    return DailyLevelupPreview(
        server_id=guild.id,
        utc_day=target_day,
        is_sample=is_sample,
        rows=preview_rows,
        pages=tuple(rendered_pages),
    )
