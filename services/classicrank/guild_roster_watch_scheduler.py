import logging
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Final

import discord

from data.classicrank.models import ClassicRankGuildRosterSnapshotRecord
from data.classicrank.queries import (
    get_classicrank_guild_daily_snapshots_for_day,
    get_classicrank_guild_roster_snapshots_by_ids,
    get_latest_prior_classicrank_guild_daily_snapshots,
)
from data.client import is_client_initialized
from data.guild_roster_watch.models import ServerGuildRosterWatchConfig
from data.guild_roster_watch.mutations import create_guild_roster_watch_post
from data.guild_roster_watch.queries import (
    get_active_guild_roster_watch_configs,
    get_guild_roster_watch_post_server_ids,
)
from data.user_characters.models import UserCharacter
from data.user_characters.queries import get_all_user_characters
from domain.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from domain.classicrank.normalization import (
    ClassicRankGuildPathNameError,
    normalize_classicrank_guild_name,
    normalize_classicrank_guild_name_key,
    normalize_classicrank_guild_path_name,
    normalize_classicrank_world,
)
from domain.guild_roster_watch.models import (
    GuildRosterCaptureResult,
    GuildRosterWatchPassStatus,
    GuildRosterWatchPostStatus,
    UnrecordedGuildRosterWatchPost,
    WatchedGuildTarget,
)
from services.classicrank.client import ClassicRankClient
from services.classicrank.guild_roster_watch import (
    capture_daily_guild_rosters,
    collect_watched_guild_targets,
    normalize_missing_guild_keys,
)
from services.classicrank.guild_roster_watch_delivery import post_guild_roster_watch_update
from services.classicrank.guild_roster_watch_types import GuildRosterWatchPassResult, GuildRosterWatchPostResult
from services.classicrank.scheduler_common import (
    DAILY_UTC_GRACE_WINDOW,
    DAILY_UTC_RETRY_BACKOFF_SECONDS,
    PendingGuildTarget,
    compute_utc_grace_sleep_seconds,
    get_utc_day_start,
    is_within_utc_grace_window,
    partition_pending_guilds,
    resolve_loop_now,
    sleep_with,
    validate_grace_window,
    wait_for_bot_ready,
    will_retry_fit_in_grace_window,
)
from services.common import resolve_now
from services.server_config.guild_roster_watch import is_guild_roster_watch_enabled
from utils.validation import ensure_utc_datetime, require_positive_float

logger = logging.getLogger(__name__)

# Catch up after a restart only during the first UTC hour so daytime restarts never post stale alerts.
GUILD_ROSTER_WATCH_GRACE_WINDOW: Final[timedelta] = DAILY_UTC_GRACE_WINDOW
GUILD_ROSTER_WATCH_RETRY_BACKOFF_SECONDS: Final[float] = DAILY_UTC_RETRY_BACKOFF_SECONDS


@dataclass(frozen=True, slots=True)
class _GuildDeliveryBatchResult:
    """Outcome of delivering daily guild roster watch posts across ready active servers."""

    post_results: tuple[GuildRosterWatchPostResult, ...] = ()
    deferred_targets: tuple[PendingGuildTarget[ServerGuildRosterWatchConfig], ...] = ()

    @property
    def deferred_guild_ids(self) -> tuple[int, ...]:
        """Returns server IDs deferred due to transient fetch failures."""
        return tuple(target.config.server_id for target in self.deferred_targets)


@dataclass(frozen=True, slots=True)
class _CapturePhaseResult:
    """Resolved snapshot state and defer/abort decisions after deduplicated guild roster capture."""

    today_snapshots: Mapping[str, ClassicRankGuildRosterSnapshotRecord]
    capture_result: GuildRosterCaptureResult
    missing_guild_keys: frozenset[str]
    missing_observed_at: Mapping[str, datetime]
    defer_failed_guild_keys: frozenset[str] = frozenset()
    abort_status: GuildRosterWatchPassStatus | None = None
    finished_at: datetime | None = None


async def _reconcile_unrecorded_sent_posts(
    *,
    entries: Sequence[UnrecordedGuildRosterWatchPost],
) -> list[UnrecordedGuildRosterWatchPost]:
    """Attempts to persist `guild_roster_watch_posts` rows for announcements already sent to Discord."""
    remaining: list[UnrecordedGuildRosterWatchPost] = []
    for entry in entries:
        try:
            await create_guild_roster_watch_post(
                server_id=entry.server_id,
                utc_day=entry.utc_day,
                departed_count=entry.departed_count,
                missing_guild_count=entry.missing_guild_count,
                posted_at=entry.posted_at,
            )
        except Exception as err:
            logger.warning(
                "Failed reconciling unrecorded guild roster watch post for server %s on %s (%s)",
                entry.server_id,
                entry.utc_day.isoformat(),
                err,
            )
            remaining.append(entry)
    return remaining


def _collect_unrecorded_sent_posts(
    *,
    post_results: Sequence[GuildRosterWatchPostResult],
    existing: Sequence[UnrecordedGuildRosterWatchPost],
    posted_at: datetime,
) -> tuple[UnrecordedGuildRosterWatchPost, ...]:
    """Appends sent-but-unrecorded deliveries so later passes reconcile DB rows without resending."""
    updated = list(existing)
    # Key by (server_id, utc_day) so entries from different UTC days for the same server can coexist.
    seen_keys = {(item.server_id, item.utc_day) for item in updated}
    for result in post_results:
        key = (result.server_id, result.utc_day)
        if result.needs_record_reconciliation and key not in seen_keys:
            updated.append(
                UnrecordedGuildRosterWatchPost(
                    server_id=result.server_id,
                    utc_day=result.utc_day,
                    departed_count=result.departed_count,
                    missing_guild_count=result.missing_guild_count,
                    posted_at=posted_at,
                )
            )
            seen_keys.add(key)
    return tuple(updated)


def _normalize_missing_observed_at(
    *,
    known_missing_keys: frozenset[str],
    known_missing_observed_at: Mapping[str, datetime] | None,
) -> dict[str, datetime]:
    """Normalizes optional `404` observation timestamps using the same key rules as `normalize_missing_guild_keys`."""
    if not known_missing_observed_at:
        return {}
    normalized: dict[str, datetime] = {}
    for raw_key, observed_at in known_missing_observed_at.items():
        clean_name = normalize_classicrank_guild_name(name=raw_key)
        if clean_name is None:
            continue
        key = normalize_classicrank_guild_name_key(name=clean_name)
        if not key or key not in known_missing_keys:
            continue
        ts = ensure_utc_datetime(observed_at)
        if key not in normalized or ts < normalized[key]:
            normalized[key] = ts
    return normalized


def _prune_stale_missing_guild_keys(
    *,
    active_configs: Sequence[ServerGuildRosterWatchConfig],
    world: str,
    today_snapshots: Mapping[str, ClassicRankGuildRosterSnapshotRecord],
    missing_guild_keys: frozenset[str],
    missing_observed_at: Mapping[str, datetime],
) -> tuple[frozenset[str], dict[str, datetime]]:
    """Drops cached `404` keys when a guild now has a daily snapshot or was registered after the `404`."""
    if not missing_guild_keys:
        return missing_guild_keys, {}

    stale_keys = {key for key in missing_guild_keys if key in today_snapshots}
    # If any active server (including already-posted ones) verified and registered a guild at or after
    # the earlier 404 observation, force a fresh ClassicRank check instead of emitting a false 404 notice.
    if missing_observed_at:
        for cfg in active_configs:
            for row in cfg.guilds:
                if row.world != world or row.normalized_guild_name not in missing_guild_keys:
                    continue
                observed_at = missing_observed_at.get(row.normalized_guild_name)
                if observed_at is not None and ensure_utc_datetime(row.created_at) >= observed_at:
                    stale_keys.add(row.normalized_guild_name)

    if not stale_keys:
        return missing_guild_keys, dict(missing_observed_at)

    kept_keys = missing_guild_keys - stale_keys
    kept_observed = {key: ts for key, ts in missing_observed_at.items() if key in kept_keys}
    return kept_keys, kept_observed


def _select_missing_capture_names(
    *,
    targets: Sequence[WatchedGuildTarget],
    today_snapshots: Mapping[str, ClassicRankGuildRosterSnapshotRecord],
    known_missing_guild_keys: Collection[str],
) -> list[str]:
    """Returns path-safe guild names that still need a ClassicRank fetch for today."""
    names: list[str] = []
    for target in targets:
        if target.normalized_name in today_snapshots or target.normalized_name in known_missing_guild_keys:
            continue
        # Skip legacy non-path-safe guild names so retries never repeatedly call ClassicRank for them.
        try:
            canonical_name = normalize_classicrank_guild_path_name(raw_name=target.name)
        except ClassicRankGuildPathNameError as err:
            logger.warning(
                "Skipping legacy non-path-safe guild name %r (%s) during daily guild roster watch capture: %s",
                target.name,
                target.world,
                err.reason,
            )
            continue
        names.append(canonical_name)
    return names


async def _capture_and_resolve_today_snapshots(
    *,
    utc_time: datetime,
    utc_day: date,
    world: str,
    client: ClassicRankClient | None,
    guild_keys: Sequence[str],
    missing_capture_names: Sequence[str],
    today_snapshots: Mapping[str, ClassicRankGuildRosterSnapshotRecord],
    known_missing_guild_keys: frozenset[str],
    known_missing_observed_at: Mapping[str, datetime],
    grace_end: datetime,
    retry_backoff_seconds: float,
    finish_time_fn: Callable[[], datetime],
) -> _CapturePhaseResult:
    """Captures missing guild rosters and decides whether to abort, defer failed servers, or proceed."""
    capture_result = await capture_daily_guild_rosters(
        curr_time=utc_time,
        utc_day=utc_day,
        world=world,
        client=client,
        guild_names=missing_capture_names,
    )
    # Always re-read today's snapshots after capture because ON CONFLICT DO NOTHING only counts
    # rows inserted by this call, so concurrent writes can leave persisted_count at 0.
    resolved_snapshots = (
        await get_classicrank_guild_daily_snapshots_for_day(
            normalized_guild_names=guild_keys,
            utc_day=utc_day,
            world=world,
        )
        if guild_keys
        else today_snapshots
    )
    resolved_missing_keys = known_missing_guild_keys | set(capture_result.missing_guild_keys)
    resolved_observed_at = dict(known_missing_observed_at)
    captured_at_utc = ensure_utc_datetime(capture_result.captured_at)
    for missing_key in capture_result.missing_guild_keys:
        if missing_key not in resolved_observed_at:
            resolved_observed_at[missing_key] = captured_at_utc
    # Restrict completeness checks to guilds watched by currently pending servers so stale 404 keys
    # from already-completed servers cannot mask a 100% transient outage on remaining servers.
    relevant_missing_keys = resolved_missing_keys.intersection(guild_keys)

    if capture_result.is_complete:
        return _CapturePhaseResult(
            today_snapshots=resolved_snapshots,
            capture_result=capture_result,
            missing_guild_keys=resolved_missing_keys,
            missing_observed_at=resolved_observed_at,
        )

    if not capture_result.is_transient_failure:
        return _CapturePhaseResult(
            today_snapshots=resolved_snapshots,
            capture_result=capture_result,
            missing_guild_keys=resolved_missing_keys,
            missing_observed_at=resolved_observed_at,
            abort_status=GuildRosterWatchPassStatus.FAILED_ERROR,
            finished_at=finish_time_fn(),
        )

    # Check the retry deadline against the post-capture clock so pass and loop agree at grace-end.
    finished_at = finish_time_fn()
    can_retry = will_retry_fit_in_grace_window(
        curr_time=finished_at,
        grace_end=grace_end,
        retry_backoff_seconds=retry_backoff_seconds,
    )
    if can_retry:
        if not resolved_snapshots and not relevant_missing_keys:
            # No pending server has any resolved snapshot or 404 notice yet; defer everything for retry.
            return _CapturePhaseResult(
                today_snapshots=resolved_snapshots,
                capture_result=capture_result,
                missing_guild_keys=resolved_missing_keys,
                missing_observed_at=resolved_observed_at,
                abort_status=GuildRosterWatchPassStatus.RETRY_TRANSIENT_FAILURE,
                finished_at=finished_at,
            )
        # Defer only servers watching a failed guild while letting unaffected servers post now.
        return _CapturePhaseResult(
            today_snapshots=resolved_snapshots,
            capture_result=capture_result,
            missing_guild_keys=resolved_missing_keys,
            missing_observed_at=resolved_observed_at,
            defer_failed_guild_keys=frozenset(capture_result.failed_guild_keys),
        )

    if not resolved_snapshots and not relevant_missing_keys:
        # Final attempt with zero snapshots and zero relevant 404 notices: skip posting so tomorrow catches up.
        return _CapturePhaseResult(
            today_snapshots=resolved_snapshots,
            capture_result=capture_result,
            missing_guild_keys=resolved_missing_keys,
            missing_observed_at=resolved_observed_at,
            abort_status=GuildRosterWatchPassStatus.FAILED_ERROR,
            finished_at=finished_at,
        )

    # Final attempt with partial snapshots or relevant 404 notices: proceed without deferring failed guilds.
    return _CapturePhaseResult(
        today_snapshots=resolved_snapshots,
        capture_result=capture_result,
        missing_guild_keys=resolved_missing_keys,
        missing_observed_at=resolved_observed_at,
    )


async def _deliver_single_guild_post(
    *,
    bot: discord.Client,
    target: PendingGuildTarget[ServerGuildRosterWatchConfig],
    utc_day: date,
    curr_time: datetime,
    world: str,
    missing_guild_keys: Collection[str],
    today_snapshots: Mapping[str, ClassicRankGuildRosterSnapshotRecord],
    prior_daily_snapshots: Mapping[str, ClassicRankGuildRosterSnapshotRecord],
    baseline_snapshots: Mapping[int, ClassicRankGuildRosterSnapshotRecord],
    registered_rows: Sequence[UserCharacter],
) -> GuildRosterWatchPostResult:
    """Delivers one server's guild roster watch announcement while isolating unexpected exceptions."""
    try:
        return await post_guild_roster_watch_update(
            guild=target.guild,
            config=target.config,
            bot=bot,
            utc_day=utc_day,
            curr_time=curr_time,
            world=world,
            missing_guild_keys=missing_guild_keys,
            today_snapshots=today_snapshots,
            prior_daily_snapshots=prior_daily_snapshots,
            baseline_snapshots=baseline_snapshots,
            registered_rows=registered_rows,
        )
    except Exception as err:
        logger.exception("Unhandled error delivering guild roster watch for server %s", target.config.server_id)
        return GuildRosterWatchPostResult(
            server_id=target.config.server_id,
            utc_day=utc_day,
            status=GuildRosterWatchPostStatus.FAILED_ERROR,
            error=err,
        )


async def _deliver_ready_guild_posts(
    *,
    bot: discord.Client,
    deliverable_targets: Sequence[PendingGuildTarget[ServerGuildRosterWatchConfig]],
    defer_failed_guild_keys: frozenset[str],
    utc_day: date,
    curr_time: datetime,
    world: str,
    missing_guild_keys: Collection[str],
    today_snapshots: Mapping[str, ClassicRankGuildRosterSnapshotRecord],
) -> _GuildDeliveryBatchResult:
    """Defers servers watching transiently failed guilds, batches shared DB reads, and posts ready servers."""
    ready_targets: list[PendingGuildTarget[ServerGuildRosterWatchConfig]] = []
    deferred_targets: list[PendingGuildTarget[ServerGuildRosterWatchConfig]] = []

    for target in deliverable_targets:
        has_failed_guild = bool(defer_failed_guild_keys) and any(
            row.world == world and row.normalized_guild_name in defer_failed_guild_keys for row in target.config.guilds
        )
        if has_failed_guild:
            deferred_targets.append(target)
        else:
            ready_targets.append(target)

    if deferred_targets:
        logger.warning(
            "Deferring guild roster watch delivery for server(s) with transient fetch failures on %s: %s",
            utc_day.isoformat(),
            ", ".join(str(target.config.server_id) for target in deferred_targets),
        )

    if not ready_targets:
        return _GuildDeliveryBatchResult(deferred_targets=tuple(deferred_targets))

    # Deduplicate and batch-read prior daily snapshots, registration baselines, and user characters
    # once across all ready servers instead of repeating those queries per server.
    present_today_keys = list(
        dict.fromkeys(
            row.normalized_guild_name
            for target in ready_targets
            for row in target.config.guilds
            if row.world == world and row.normalized_guild_name in today_snapshots
        )
    )
    baseline_snapshot_ids = list(
        dict.fromkeys(
            row.baseline_snapshot_id
            for target in ready_targets
            for row in target.config.guilds
            if row.world == world and row.normalized_guild_name in today_snapshots
        )
    )

    prior_daily_snapshots: dict[str, ClassicRankGuildRosterSnapshotRecord] = (
        await get_latest_prior_classicrank_guild_daily_snapshots(
            normalized_guild_names=present_today_keys,
            before_day=utc_day,
            world=world,
        )
        if present_today_keys
        else {}
    )
    baseline_snapshots: dict[int, ClassicRankGuildRosterSnapshotRecord] = (
        await get_classicrank_guild_roster_snapshots_by_ids(snapshot_ids=baseline_snapshot_ids)
        if baseline_snapshot_ids
        else {}
    )
    registered_rows: list[UserCharacter] = await get_all_user_characters() if present_today_keys else []

    results = [
        await _deliver_single_guild_post(
            bot=bot,
            target=target,
            utc_day=utc_day,
            curr_time=curr_time,
            world=world,
            missing_guild_keys=missing_guild_keys,
            today_snapshots=today_snapshots,
            prior_daily_snapshots=prior_daily_snapshots,
            baseline_snapshots=baseline_snapshots,
            registered_rows=registered_rows,
        )
        for target in ready_targets
    ]
    return _GuildDeliveryBatchResult(
        post_results=tuple(results),
        deferred_targets=tuple(deferred_targets),
    )


def is_within_guild_roster_watch_grace_window(
    *,
    curr_time: datetime,
    grace_window: timedelta = GUILD_ROSTER_WATCH_GRACE_WINDOW,
) -> bool:
    """Returns True when `curr_time` falls within `[00:00:00 UTC, grace_window)` of its UTC date."""
    return is_within_utc_grace_window(curr_time=curr_time, grace_window=grace_window)


def compute_guild_roster_watch_sleep_seconds(
    *,
    started_at: datetime,
    finished_at: datetime,
    should_retry: bool,
    retry_backoff_seconds: float = GUILD_ROSTER_WATCH_RETRY_BACKOFF_SECONDS,
    grace_window: timedelta = GUILD_ROSTER_WATCH_GRACE_WINDOW,
) -> float:
    """Computes sleep duration until either the next grace-window retry or next UTC 00:00:01."""
    return compute_utc_grace_sleep_seconds(
        started_at=started_at,
        finished_at=finished_at,
        should_retry=should_retry,
        retry_backoff_seconds=retry_backoff_seconds,
        grace_window=grace_window,
    )


async def run_guild_roster_watch_pass(
    *,
    bot: discord.Client,
    connect_db: bool = True,
    curr_time: datetime | None = None,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    client: ClassicRankClient | None = None,
    grace_window: timedelta = GUILD_ROSTER_WATCH_GRACE_WINDOW,
    retry_backoff_seconds: float = GUILD_ROSTER_WATCH_RETRY_BACKOFF_SECONDS,
    known_missing_guild_keys: Collection[str] = (),
    known_missing_observed_at: Mapping[str, datetime] | None = None,
    unrecorded_sent_posts: Sequence[UnrecordedGuildRosterWatchPost] = (),
    now_fn: Callable[[], datetime] | None = None,
) -> GuildRosterWatchPassResult:
    """Runs one grace-window guild roster capture and pending per-server departure delivery pass."""
    validated_window = validate_grace_window(grace_window=grace_window)
    validated_backoff = require_positive_float(value=retry_backoff_seconds, name="retry_backoff_seconds")
    normalized_world = normalize_classicrank_world(world=world)

    utc_time = resolve_now(curr_time=curr_time) if curr_time is not None else resolve_loop_now(now_fn=now_fn)
    utc_day = utc_time.date()
    grace_end = get_utc_day_start(curr_time=utc_time) + validated_window
    # Keep older unrecorded entries queued across UTC midnight until their DB rows are persisted.
    remaining_unrecorded: list[UnrecordedGuildRosterWatchPost] = list(unrecorded_sent_posts)
    resolved_missing_keys: frozenset[str] = frozenset(
        normalize_missing_guild_keys(missing_guild_keys=known_missing_guild_keys)
    )
    resolved_missing_observed_at: dict[str, datetime] = _normalize_missing_observed_at(
        known_missing_keys=resolved_missing_keys,
        known_missing_observed_at=known_missing_observed_at,
    )

    def _resolve_pass_finish_time() -> datetime:
        if now_fn is not None:
            return resolve_loop_now(now_fn=now_fn)
        if curr_time is not None:
            return utc_time
        return resolve_now()

    def _can_retry_at(*, at_time: datetime) -> bool:
        return will_retry_fit_in_grace_window(
            curr_time=at_time,
            grace_end=grace_end,
            retry_backoff_seconds=validated_backoff,
        )

    def _build_result(
        *,
        status: GuildRosterWatchPassStatus,
        capture_result: GuildRosterCaptureResult | None = None,
        post_results: tuple[GuildRosterWatchPostResult, ...] = (),
        missing_guild_ids: tuple[int, ...] = (),
        unavailable_guild_ids: tuple[int, ...] = (),
        deferred_guild_ids: tuple[int, ...] = (),
        error: Exception | None = None,
        finished_at: datetime | None = None,
        unrecorded: Sequence[UnrecordedGuildRosterWatchPost] = (),
    ) -> GuildRosterWatchPassResult:
        return GuildRosterWatchPassResult(
            utc_day=utc_day,
            started_at=utc_time,
            status=status,
            capture_result=capture_result,
            post_results=post_results,
            missing_guild_ids=missing_guild_ids,
            unavailable_guild_ids=unavailable_guild_ids,
            deferred_guild_ids=deferred_guild_ids,
            missing_roster_guild_keys=tuple(sorted(resolved_missing_keys)),
            missing_roster_observed_at=tuple(
                sorted((key, ts) for key, ts in resolved_missing_observed_at.items() if key in resolved_missing_keys)
            ),
            error=error,
            finished_at=finished_at,
            unrecorded_sent_posts=tuple(unrecorded),
        )

    # Skip cleanly with zero DB or API traffic when ClassicRank read key is not configured.
    if not is_guild_roster_watch_enabled():
        return _build_result(
            status=GuildRosterWatchPassStatus.SKIPPED_DISABLED,
            finished_at=utc_time,
            unrecorded=remaining_unrecorded,
        )

    if utc_time >= grace_end:
        return _build_result(
            status=GuildRosterWatchPassStatus.SKIPPED_OUTSIDE_GRACE_WINDOW,
            finished_at=utc_time,
            unrecorded=remaining_unrecorded,
        )

    if not (connect_db and is_client_initialized()):
        return _build_result(
            status=GuildRosterWatchPassStatus.SKIPPED_DB_UNAVAILABLE,
            finished_at=utc_time,
            unrecorded=remaining_unrecorded,
        )

    is_ready_fn = getattr(bot, "is_ready", None)
    if callable(is_ready_fn) and is_ready_fn() is False:
        return _build_result(
            status=GuildRosterWatchPassStatus.SKIPPED_BOT_NOT_READY,
            finished_at=utc_time,
            unrecorded=remaining_unrecorded,
        )

    try:
        # Reconcile previously sent-but-unrecorded deliveries before reading posted_server_ids
        # so recovered servers are treated as completed and never double-posted to Discord.
        if remaining_unrecorded:
            remaining_unrecorded = await _reconcile_unrecorded_sent_posts(entries=remaining_unrecorded)
        # Only today's unrecorded deliveries block re-sending today; older entries stay queued
        # for DB reconciliation without blocking today's run for that server.
        today_unrecorded_server_ids = {item.server_id for item in remaining_unrecorded if item.utc_day == utc_day}

        # Phase 1: Inspect active watch configs, already-posted servers, and existing today snapshots.
        active_configs = await get_active_guild_roster_watch_configs()
        if not active_configs:
            finished_at = _resolve_pass_finish_time()
            should_retry_reconcile = bool(remaining_unrecorded) and _can_retry_at(at_time=finished_at)
            return _build_result(
                status=(
                    GuildRosterWatchPassStatus.RETRY_TRANSIENT_FAILURE
                    if should_retry_reconcile
                    else GuildRosterWatchPassStatus.COMPLETED
                ),
                finished_at=finished_at,
                unrecorded=remaining_unrecorded,
            )

        posted_server_ids = await get_guild_roster_watch_post_server_ids(utc_day=utc_day)
        pending_configs = [
            cfg
            for cfg in active_configs
            if cfg.server_id not in posted_server_ids and cfg.server_id not in today_unrecorded_server_ids
        ]
        if not pending_configs:
            finished_at = _resolve_pass_finish_time()
            should_retry_reconcile = bool(remaining_unrecorded) and _can_retry_at(at_time=finished_at)
            return _build_result(
                status=(
                    GuildRosterWatchPassStatus.RETRY_TRANSIENT_FAILURE
                    if should_retry_reconcile
                    else GuildRosterWatchPassStatus.COMPLETED
                ),
                finished_at=finished_at,
                unrecorded=remaining_unrecorded,
            )

        partition = partition_pending_guilds(
            bot=bot,
            pending_configs=pending_configs,
            utc_day=utc_day,
            feature_label="guild roster watch",
            get_server_id=lambda cfg: cfg.server_id,
        )
        # Still capture snapshots for temporarily unavailable Discord guilds so recovery retries have data ready.
        capturable_configs = [target.config for target in partition.deliverable] + list(partition.unavailable_configs)
        if not capturable_configs:
            finished_at = _resolve_pass_finish_time()
            should_retry_reconcile = bool(remaining_unrecorded) and _can_retry_at(at_time=finished_at)
            return _build_result(
                status=(
                    GuildRosterWatchPassStatus.RETRY_TRANSIENT_FAILURE
                    if should_retry_reconcile
                    else GuildRosterWatchPassStatus.COMPLETED
                ),
                missing_guild_ids=partition.missing_guild_ids,
                finished_at=finished_at,
                unrecorded=remaining_unrecorded,
            )

        targets = collect_watched_guild_targets(configs=capturable_configs, world=normalized_world)
        guild_keys = [target.normalized_name for target in targets]
        today_snapshots: Mapping[str, ClassicRankGuildRosterSnapshotRecord] = (
            await get_classicrank_guild_daily_snapshots_for_day(
                normalized_guild_names=guild_keys,
                utc_day=utc_day,
                world=normalized_world,
            )
            if guild_keys
            else {}
        )
        # Drop stale 404 cache entries if a guild now has a daily snapshot or was freshly registered after 404.
        resolved_missing_keys, resolved_missing_observed_at = _prune_stale_missing_guild_keys(
            active_configs=active_configs,
            world=normalized_world,
            today_snapshots=today_snapshots,
            missing_guild_keys=resolved_missing_keys,
            missing_observed_at=resolved_missing_observed_at,
        )
        missing_capture_names = _select_missing_capture_names(
            targets=targets,
            today_snapshots=today_snapshots,
            known_missing_guild_keys=resolved_missing_keys,
        )

        # Phase 2: Capture missing live guild rosters once across all active servers.
        capture_result: GuildRosterCaptureResult | None = None
        defer_failed_guild_keys: frozenset[str] = frozenset()
        if missing_capture_names:
            capture_phase = await _capture_and_resolve_today_snapshots(
                utc_time=utc_time,
                utc_day=utc_day,
                world=normalized_world,
                client=client,
                guild_keys=guild_keys,
                missing_capture_names=missing_capture_names,
                today_snapshots=today_snapshots,
                known_missing_guild_keys=resolved_missing_keys,
                known_missing_observed_at=resolved_missing_observed_at,
                grace_end=grace_end,
                retry_backoff_seconds=validated_backoff,
                finish_time_fn=_resolve_pass_finish_time,
            )
            today_snapshots = capture_phase.today_snapshots
            capture_result = capture_phase.capture_result
            resolved_missing_keys = capture_phase.missing_guild_keys
            resolved_missing_observed_at = dict(capture_phase.missing_observed_at)
            defer_failed_guild_keys = capture_phase.defer_failed_guild_keys
            if capture_phase.abort_status is not None:
                return _build_result(
                    status=capture_phase.abort_status,
                    capture_result=capture_result,
                    missing_guild_ids=partition.missing_guild_ids,
                    unavailable_guild_ids=partition.unavailable_guild_ids,
                    error=capture_result.error,
                    finished_at=capture_phase.finished_at,
                    unrecorded=remaining_unrecorded,
                )

        # Phase 3: Compute departures and deliver per-server updates for ready deliverable guilds.
        delivery = (
            await _deliver_ready_guild_posts(
                bot=bot,
                deliverable_targets=partition.deliverable,
                defer_failed_guild_keys=defer_failed_guild_keys,
                utc_day=utc_day,
                curr_time=utc_time,
                world=normalized_world,
                missing_guild_keys=resolved_missing_keys,
                today_snapshots=today_snapshots,
            )
            if partition.deliverable
            else _GuildDeliveryBatchResult()
        )
        post_results = delivery.post_results
        deferred_guild_ids = delivery.deferred_guild_ids
        # Record any sent-but-unrecorded posts from initial Phase 3 delivery immediately so an
        # exception inside the fallback flush below cannot drop them from reconciliation state.
        remaining_unrecorded = list(
            _collect_unrecorded_sent_posts(
                post_results=post_results,
                existing=remaining_unrecorded,
                posted_at=utc_time,
            )
        )

        finished_at = _resolve_pass_finish_time()
        # If Phase 3 pushed the clock past the grace retry cutoff, deliver deferred servers immediately
        # (skipping failed guilds without false departures) so Day 1 departures on succeeded guilds are never lost.
        if delivery.deferred_targets and not _can_retry_at(at_time=finished_at):
            logger.warning(
                "Grace retry cutoff passed during delivery on %s; flushing deferred server(s) immediately: %s",
                utc_day.isoformat(),
                ", ".join(str(target.config.server_id) for target in delivery.deferred_targets),
            )
            fallback_delivery = await _deliver_ready_guild_posts(
                bot=bot,
                deliverable_targets=delivery.deferred_targets,
                defer_failed_guild_keys=frozenset(),
                utc_day=utc_day,
                curr_time=utc_time,
                world=normalized_world,
                missing_guild_keys=resolved_missing_keys,
                today_snapshots=today_snapshots,
            )
            post_results = (*post_results, *fallback_delivery.post_results)
            remaining_unrecorded = list(
                _collect_unrecorded_sent_posts(
                    post_results=fallback_delivery.post_results,
                    existing=remaining_unrecorded,
                    posted_at=utc_time,
                )
            )
            deferred_guild_ids = ()
            finished_at = _resolve_pass_finish_time()

        next_unrecorded = tuple(remaining_unrecorded)

        has_partial_send = any(result.is_partial_send for result in post_results)
        has_retryable_issue = (
            bool(deferred_guild_ids)
            or bool(partition.unavailable_guild_ids)
            or any(result.is_retryable for result in post_results)
            or bool(next_unrecorded)
        )
        should_retry = has_retryable_issue and _can_retry_at(at_time=finished_at)
        if should_retry:
            pass_status = GuildRosterWatchPassStatus.RETRY_TRANSIENT_FAILURE
            pass_error = capture_result.error if (deferred_guild_ids and capture_result is not None) else None
        elif has_retryable_issue or has_partial_send:
            # No retry fits before grace end (or a partial multi-page send cannot safely be retried);
            # surface an explicit failure instead of COMPLETED while leaving incomplete rows unrecorded.
            pass_status = GuildRosterWatchPassStatus.FAILED_ERROR
            has_deferred_missing_snapshots = any(
                result.status is GuildRosterWatchPostStatus.DEFERRED_MISSING_SNAPSHOTS for result in post_results
            )
            if has_deferred_missing_snapshots and capture_result is not None and capture_result.error is not None:
                pass_error = capture_result.error
            else:
                pass_error = next(
                    (
                        result.error
                        for result in post_results
                        if (result.is_retryable or result.is_partial_send) and result.error is not None
                    ),
                    None,
                )
        else:
            pass_status = GuildRosterWatchPassStatus.COMPLETED
            pass_error = None

        return _build_result(
            status=pass_status,
            capture_result=capture_result,
            post_results=post_results,
            missing_guild_ids=partition.missing_guild_ids,
            unavailable_guild_ids=partition.unavailable_guild_ids,
            deferred_guild_ids=deferred_guild_ids,
            error=pass_error,
            finished_at=finished_at,
            unrecorded=next_unrecorded,
        )
    except Exception as err:
        logger.exception("Unexpected error during guild roster watch scheduler pass for %s", utc_day.isoformat())
        finished_at = _resolve_pass_finish_time()
        status = (
            GuildRosterWatchPassStatus.RETRY_TRANSIENT_FAILURE
            if _can_retry_at(at_time=finished_at)
            else GuildRosterWatchPassStatus.FAILED_ERROR
        )
        return _build_result(
            status=status,
            error=err,
            finished_at=finished_at,
            unrecorded=remaining_unrecorded,
        )


async def run_guild_roster_watch_loop(
    *,
    bot: discord.Client,
    connect_db: bool = True,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    client: ClassicRankClient | None = None,
    grace_window: timedelta = GUILD_ROSTER_WATCH_GRACE_WINDOW,
    retry_backoff_seconds: float = GUILD_ROSTER_WATCH_RETRY_BACKOFF_SECONDS,
    now_fn: Callable[[], datetime] | None = None,
    sleep_fn: Callable[[float], Awaitable[None]] | None = None,
) -> None:
    """Runs daily ClassicRank guild roster capture and departure alerts at 00:00 UTC with grace catch-up."""
    validated_window = validate_grace_window(grace_window=grace_window)
    validated_backoff = require_positive_float(value=retry_backoff_seconds, name="retry_backoff_seconds")
    normalized_world = normalize_classicrank_world(world=world)
    unrecorded_sent_posts: tuple[UnrecordedGuildRosterWatchPost, ...] = ()
    known_missing_day: date | None = None
    known_missing_guild_keys: frozenset[str] = frozenset()
    known_missing_observed_at: dict[str, datetime] = {}
    clock: Callable[[], datetime] = now_fn if now_fn is not None else resolve_now

    while not bot.is_closed():
        # Wait until Discord's guild and channel cache is ready before evaluating active watch servers.
        await wait_for_bot_ready(bot=bot)
        if bot.is_closed():
            break

        started_at = resolve_loop_now(now_fn=clock)
        # Preserve today's known 404 guild keys and observation timestamps across grace-window retries,
        # clearing them on UTC rollover so guilds that reappear on ClassicRank resume diffing the next day.
        is_same_day = known_missing_day == started_at.date()
        day_missing_keys = known_missing_guild_keys if is_same_day else ()
        day_missing_observed_at = known_missing_observed_at if is_same_day else {}
        pass_result = await run_guild_roster_watch_pass(
            bot=bot,
            connect_db=connect_db,
            curr_time=started_at,
            world=normalized_world,
            client=client,
            grace_window=validated_window,
            retry_backoff_seconds=validated_backoff,
            known_missing_guild_keys=day_missing_keys,
            known_missing_observed_at=day_missing_observed_at,
            unrecorded_sent_posts=unrecorded_sent_posts,
            now_fn=clock,
        )
        unrecorded_sent_posts = pass_result.unrecorded_sent_posts
        known_missing_day = pass_result.utc_day
        known_missing_guild_keys = frozenset(pass_result.missing_roster_guild_keys)
        known_missing_observed_at = dict(pass_result.missing_roster_observed_at)
        if bot.is_closed():
            break

        finished_at = pass_result.finished_at if pass_result.finished_at is not None else resolve_loop_now(now_fn=clock)
        should_retry = pass_result.status in (
            GuildRosterWatchPassStatus.RETRY_TRANSIENT_FAILURE,
            GuildRosterWatchPassStatus.SKIPPED_BOT_NOT_READY,
        ) or (connect_db and pass_result.status is GuildRosterWatchPassStatus.SKIPPED_DB_UNAVAILABLE)
        delay = compute_guild_roster_watch_sleep_seconds(
            started_at=started_at,
            finished_at=finished_at,
            should_retry=should_retry,
            retry_backoff_seconds=validated_backoff,
            grace_window=validated_window,
        )
        await sleep_with(delay=delay, sleep_fn=sleep_fn)
