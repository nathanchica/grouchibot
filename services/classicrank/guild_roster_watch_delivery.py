import asyncio
import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Final

import discord

from data.classicrank.models import ClassicRankGuildRosterSnapshotRecord
from data.guild_roster_watch.models import GuildRosterWatchPostRecord, ServerGuildRosterWatchConfig
from data.guild_roster_watch.mutations import create_guild_roster_watch_post
from data.guild_roster_watch.queries import get_guild_roster_watch_post_server_ids
from data.user_characters.models import UserCharacter
from domain.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from domain.guild_roster_watch.models import GuildRosterWatchContext, GuildRosterWatchPostStatus
from services.classicrank.guild_roster_watch import (
    compute_guild_roster_departures,
    normalize_missing_guild_keys,
    resolve_guild_roster_watch_context,
)
from services.classicrank.guild_roster_watch_types import GuildRosterWatchPostResult
from services.common import get_embed_color
from services.server_config.guild_roster_watch import GUILD_ROSTER_WATCH_REQUIRED_PERMISSIONS
from utils.discord import (
    GuildChannelResolution,
    GuildChannelStatus,
    MessageableChannel,
    resolve_guild_channel,
)
from utils.lock import KeyedAsyncLock
from utils.perms import get_missing_channel_permissions
from views.classicrank.guild_roster_watch_formatting import build_guild_roster_watch_embeds

logger = logging.getLogger(__name__)

# Serialize in-process delivery per (server_id, utc_day) so concurrent passes cannot double-post.
DEFAULT_GUILD_ROSTER_WATCH_POST_LOCKS: Final[KeyedAsyncLock[tuple[int, date]]] = KeyedAsyncLock()

# Briefly retry post-send completion writes to reduce the window where Discord succeeded but DB blipped.
_POST_RECORD_MAX_ATTEMPTS: Final[int] = 3
_POST_RECORD_RETRY_DELAY_SECONDS: Final[float] = 0.25


@dataclass(frozen=True, slots=True)
class _EmbedDeliveryResult:
    """Outcome of sending paginated embeds sequentially to a Discord channel."""

    messages_sent: int
    error: Exception | None = None

    @property
    def succeeded(self) -> bool:
        """Returns True when every embed page delivered without a Discord API failure."""
        return self.error is None


@dataclass(slots=True)
class _DeliveryProgress:
    """Mutable counters tracked across a locked server delivery pass for accurate error reporting."""

    departed_count: int = 0
    missing_guild_count: int = 0
    skipped_guild_count: int = 0
    page_count: int = 0
    messages_sent: int = 0


async def _record_guild_roster_watch_post_with_retry(
    *,
    server_id: int,
    utc_day: date,
    departed_count: int,
    missing_guild_count: int,
    posted_at: datetime,
) -> GuildRosterWatchPostRecord | None:
    """Retries recording a sent guild roster watch post briefly so transient DB blips do not leave it unrecorded."""
    for attempt in range(1, _POST_RECORD_MAX_ATTEMPTS + 1):
        try:
            return await create_guild_roster_watch_post(
                server_id=server_id,
                utc_day=utc_day,
                departed_count=departed_count,
                missing_guild_count=missing_guild_count,
                posted_at=posted_at,
            )
        except Exception as err:
            if attempt >= _POST_RECORD_MAX_ATTEMPTS:
                raise
            logger.warning(
                "Attempt %d/%d failed recording guild roster watch post for server %s on %s (%s); retrying",
                attempt,
                _POST_RECORD_MAX_ATTEMPTS,
                server_id,
                utc_day.isoformat(),
                err,
            )
            await asyncio.sleep(_POST_RECORD_RETRY_DELAY_SECONDS)
    return None


async def _deliver_embeds(
    *,
    guild_id: int,
    channel_id: int,
    channel: MessageableChannel,
    embeds: Sequence[discord.Embed],
    progress: _DeliveryProgress,
) -> _EmbedDeliveryResult:
    """Sends announcement embeds sequentially with mentions disabled, stopping on first failure."""
    total_pages = len(embeds)
    for page_number, embed in enumerate(embeds, start=1):
        try:
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except (discord.Forbidden, discord.HTTPException) as err:
            logger.warning(
                "Failed sending guild roster watch page %d/%d for server %s in channel %s (%s)",
                page_number,
                total_pages,
                guild_id,
                channel_id,
                err,
            )
            return _EmbedDeliveryResult(messages_sent=progress.messages_sent, error=err)
        # Update shared progress immediately after each send so non-HTTPException failures on later pages
        # never reset messages_sent to 0 and falsely mark a partial multi-page post as retryable.
        progress.messages_sent += 1
    return _EmbedDeliveryResult(messages_sent=progress.messages_sent)


def _log_channel_resolution_failure(*, guild_id: int, resolution: GuildChannelResolution) -> None:
    """Logs a contextual warning when resolving a server's guild roster watch channel fails."""
    if resolution.status is GuildChannelStatus.TRANSIENT_ERROR:
        logger.warning(
            "Failed to resolve guild roster watch channel %s for server %s (transient=True): %s",
            resolution.channel_id,
            guild_id,
            resolution.error,
        )
    elif resolution.status is GuildChannelStatus.WRONG_GUILD:
        logger.warning(
            "Skipping guild roster watch post for server %s: channel %s does not belong to this server",
            guild_id,
            resolution.channel_id,
        )
    elif resolution.status is GuildChannelStatus.NOT_MESSAGEABLE or (
        resolution.status is GuildChannelStatus.NOT_FOUND and resolution.error is None
    ):
        logger.warning(
            "Skipping guild roster watch post for server %s: channel %s is missing or not messageable",
            guild_id,
            resolution.channel_id,
        )
    else:
        logger.warning(
            "Skipping guild roster watch post for server %s: failed to resolve channel %s (%s)",
            guild_id,
            resolution.channel_id,
            resolution.error,
        )


async def _post_guild_roster_watch_update_locked(
    *,
    guild: discord.Guild,
    config: ServerGuildRosterWatchConfig,
    bot: discord.Client | None,
    ctx: GuildRosterWatchContext,
    missing_guild_keys: Collection[str],
    today_snapshots: Mapping[str, ClassicRankGuildRosterSnapshotRecord] | None,
    prior_daily_snapshots: Mapping[str, ClassicRankGuildRosterSnapshotRecord] | None,
    baseline_snapshots: Mapping[int, ClassicRankGuildRosterSnapshotRecord] | None,
    registered_rows: Sequence[UserCharacter] | None,
    progress: _DeliveryProgress,
) -> GuildRosterWatchPostResult:
    """Executes the locked per-server check, format, non-pinging Discord send, and DB completion write."""

    def _result(
        *,
        status: GuildRosterWatchPostStatus,
        recorded: bool = False,
        missing_permissions: tuple[str, ...] = (),
        error: Exception | None = None,
    ) -> GuildRosterWatchPostResult:
        return GuildRosterWatchPostResult(
            server_id=guild.id,
            utc_day=ctx.utc_day,
            status=status,
            departed_count=progress.departed_count,
            missing_guild_count=progress.missing_guild_count,
            skipped_guild_count=progress.skipped_guild_count,
            page_count=progress.page_count,
            messages_sent=progress.messages_sent,
            recorded=recorded,
            missing_permissions=missing_permissions,
            error=error,
        )

    assert config.channel_id is not None

    posted_server_ids = await get_guild_roster_watch_post_server_ids(utc_day=ctx.utc_day)
    if guild.id in posted_server_ids:
        logger.debug(
            "Skipping guild roster watch post for server %s on %s: already posted",
            guild.id,
            ctx.utc_day.isoformat(),
        )
        return _result(status=GuildRosterWatchPostStatus.SKIPPED_ALREADY_POSTED)

    # Phase 1: Compute departures and daily 404 guild notices isolated to this server's baselines.
    diff = await compute_guild_roster_departures(
        guild=guild,
        config=config,
        bot=bot,
        utc_day=ctx.utc_day,
        curr_time=ctx.curr_time,
        world=ctx.world,
        missing_guild_keys=missing_guild_keys,
        today_snapshots=today_snapshots,
        prior_daily_snapshots=prior_daily_snapshots,
        baseline_snapshots=baseline_snapshots,
        registered_rows=registered_rows,
    )
    progress.departed_count = diff.departed_count
    progress.missing_guild_count = diff.missing_guild_count
    progress.skipped_guild_count = len(diff.skipped_guild_names)

    # Do not mark the day complete when no updates were found solely because one or more guild snapshots
    # were skipped; leaving the day unrecorded lets a later retry inside the grace window evaluate them.
    if not diff.has_updates:
        if diff.skipped_guild_names:
            logger.warning(
                "Deferring guild roster watch completion for server %s on %s: skipped guild snapshot(s) (%s)",
                guild.id,
                ctx.utc_day.isoformat(),
                ", ".join(diff.skipped_guild_names),
            )
            return _result(status=GuildRosterWatchPostStatus.DEFERRED_MISSING_SNAPSHOTS)

        # Quiet days stay silent in Discord but still record completion so restarts never re-evaluate today.
        post_record = await create_guild_roster_watch_post(
            server_id=guild.id,
            utc_day=ctx.utc_day,
            departed_count=0,
            missing_guild_count=0,
            posted_at=ctx.curr_time,
        )
        return _result(
            status=GuildRosterWatchPostStatus.NO_UPDATES,
            recorded=post_record is not None,
        )

    # Phase 2: Resolve the configured channel and confirm the bot has view, send, and embed permissions.
    resolution = await resolve_guild_channel(guild=guild, channel_id=config.channel_id)
    channel = resolution.messageable_channel
    if channel is None:
        _log_channel_resolution_failure(guild_id=guild.id, resolution=resolution)
        # Surface transient REST errors (429/5xx) as FAILED_ERROR so the scheduler retries within grace.
        status = (
            GuildRosterWatchPostStatus.FAILED_ERROR
            if resolution.is_transient_error
            else GuildRosterWatchPostStatus.SKIPPED_MISSING_CHANNEL
        )
        return _result(status=status, error=resolution.error)

    missing_permissions = get_missing_channel_permissions(
        guild=guild,
        channel=resolution.channel,
        required_permissions=GUILD_ROSTER_WATCH_REQUIRED_PERMISSIONS,
    )
    if missing_permissions:
        logger.warning(
            "Skipping guild roster watch post for server %s in channel %s: missing permissions (%s)",
            guild.id,
            config.channel_id,
            ", ".join(missing_permissions),
        )
        return _result(
            status=GuildRosterWatchPostStatus.SKIPPED_MISSING_PERMISSIONS,
            missing_permissions=missing_permissions,
        )

    # Phase 3: Build themed paginated embeds, deliver with mentions disabled, and record completion.
    embed_color = await get_embed_color(guild_id=guild.id)
    embeds = build_guild_roster_watch_embeds(
        departures=diff.departures,
        missing_guild_names=diff.missing_guild_names,
        embed_color=embed_color,
        source_timestamp=diff.source_captured_at or ctx.curr_time,
    )
    progress.page_count = len(embeds)

    delivery = await _deliver_embeds(
        guild_id=guild.id,
        channel_id=config.channel_id,
        channel=channel,
        embeds=embeds,
        progress=progress,
    )
    if not delivery.succeeded:
        return _result(status=GuildRosterWatchPostStatus.FAILED_SEND, error=delivery.error)

    post_record = await _record_guild_roster_watch_post_with_retry(
        server_id=guild.id,
        utc_day=ctx.utc_day,
        departed_count=progress.departed_count,
        missing_guild_count=progress.missing_guild_count,
        posted_at=ctx.curr_time,
    )
    return _result(
        status=GuildRosterWatchPostStatus.POSTED,
        recorded=post_record is not None,
    )


async def post_guild_roster_watch_update(
    *,
    guild: discord.Guild,
    config: ServerGuildRosterWatchConfig,
    bot: discord.Client | None = None,
    utc_day: date | None = None,
    curr_time: datetime | None = None,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    missing_guild_keys: Collection[str] = (),
    today_snapshots: Mapping[str, ClassicRankGuildRosterSnapshotRecord] | None = None,
    prior_daily_snapshots: Mapping[str, ClassicRankGuildRosterSnapshotRecord] | None = None,
    baseline_snapshots: Mapping[int, ClassicRankGuildRosterSnapshotRecord] | None = None,
    registered_rows: Sequence[UserCharacter] | None = None,
    locks: KeyedAsyncLock[tuple[int, date]] = DEFAULT_GUILD_ROSTER_WATCH_POST_LOCKS,
) -> GuildRosterWatchPostResult:
    """Computes, formats, delivers non-pinging embeds, and records daily watch completion for one server."""
    ctx = resolve_guild_roster_watch_context(curr_time=curr_time, utc_day=utc_day, world=world)
    if config.server_id != guild.id:
        raise ValueError("config.server_id must match guild.id")
    # Validate missing_guild_keys before incomplete-config returns or the exception handler below.
    normalized_missing_keys = normalize_missing_guild_keys(missing_guild_keys=missing_guild_keys)

    # Skip incomplete configs without recording completion so finishing setup within the grace window can post.
    has_world_guilds = any(row.world == ctx.world for row in config.guilds)
    if config.channel_id is None or not has_world_guilds:
        logger.debug("Skipping guild roster watch post for server %s: incomplete config", guild.id)
        return GuildRosterWatchPostResult(
            server_id=guild.id,
            utc_day=ctx.utc_day,
            status=GuildRosterWatchPostStatus.SKIPPED_INCOMPLETE_CONFIG,
        )

    progress = _DeliveryProgress()
    try:
        # Hold a per-server/per-day in-process lock across the pre-check, Discord send, and completion write
        # so overlapping passes cannot both pass the idempotency check before the first writes to PostgreSQL.
        async with locks.acquire((guild.id, ctx.utc_day)):
            return await _post_guild_roster_watch_update_locked(
                guild=guild,
                config=config,
                bot=bot,
                ctx=ctx,
                missing_guild_keys=normalized_missing_keys,
                today_snapshots=today_snapshots,
                prior_daily_snapshots=prior_daily_snapshots,
                baseline_snapshots=baseline_snapshots,
                registered_rows=registered_rows,
                progress=progress,
            )
    except Exception as err:
        # Isolate unexpected per-server failures so callers iterating across servers keep progressing.
        logger.exception("Unexpected error during guild roster watch delivery for server %s", guild.id)
        return GuildRosterWatchPostResult(
            server_id=guild.id,
            utc_day=ctx.utc_day,
            status=GuildRosterWatchPostStatus.FAILED_ERROR,
            departed_count=progress.departed_count,
            missing_guild_count=progress.missing_guild_count,
            skipped_guild_count=progress.skipped_guild_count,
            page_count=progress.page_count,
            messages_sent=progress.messages_sent,
            error=err,
        )
