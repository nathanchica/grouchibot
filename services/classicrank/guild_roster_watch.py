import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum

import discord

from data.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from data.classicrank.models import ClassicRankGuildRosterSnapshotRecord
from data.classicrank.mutations import record_classicrank_guild_daily_snapshot
from data.classicrank.queries import (
    get_classicrank_guild_daily_snapshots_for_day,
    get_classicrank_guild_roster_snapshots_by_ids,
    get_latest_prior_classicrank_guild_daily_snapshots,
)
from data.classicrank.types import ClassicRankGuild
from data.classicrank.validators import (
    ClassicRankGuildPathNameError,
    normalize_classicrank_character_name,
    normalize_classicrank_character_name_key,
    normalize_classicrank_guild_name,
    normalize_classicrank_guild_name_key,
    normalize_classicrank_guild_path_name,
    normalize_classicrank_world,
)
from data.common.validators import ensure_utc_datetime
from data.guild_roster_watch.models import ServerGuildRosterWatchConfig, ServerGuildRosterWatchGuild
from data.guild_roster_watch.queries import get_active_guild_roster_watch_configs
from data.user_characters.models import UserCharacter
from data.user_characters.queries import get_all_user_characters
from services.classicrank.client import ClassicRankClient, get_classicrank_client
from services.classicrank.errors import ClassicRankError, ClassicRankErrorCode
from services.classicrank.guild_roster_watch_types import (
    DepartedGuildMember,
    GuildRosterCaptureResult,
    GuildRosterWatchDiff,
    WatchedGuildTarget,
)
from services.common import resolve_now
from utils.user import resolve_display_names
from utils.validation import is_plain_date

logger = logging.getLogger(__name__)


class _PriorSnapshotOutcome(StrEnum):
    """Outcome of selecting a prior snapshot for a watched guild."""

    SELECTED = "selected"
    LATE_BASELINE = "late_baseline"
    INVALID = "invalid"


@dataclass(frozen=True, slots=True)
class _PriorSnapshotSelection:
    """Resolved prior snapshot or explicit reason a watched guild was not diffed."""

    outcome: _PriorSnapshotOutcome
    snapshot: ClassicRankGuildRosterSnapshotRecord | None = None


@dataclass(frozen=True, slots=True)
class GuildRosterWatchContext:
    """Validated UTC timestamp, target UTC day, and normalized ClassicRank world."""

    curr_time: datetime
    utc_day: date
    world: str


def _resolve_target_day(*, curr_time: datetime, utc_day: date | None) -> date:
    """Returns `utc_day` after strict plain-date validation, defaulting to `curr_time`'s UTC date."""
    if utc_day is None:
        return curr_time.date()
    if not is_plain_date(utc_day):
        raise ValueError("utc_day must be a date (not a datetime)")
    return utc_day


def _deduplicate_raw_guild_targets(
    *,
    guild_names: Sequence[str],
    world: str,
) -> tuple[list[WatchedGuildTarget], list[str]]:
    """Normalizes, validates, and deduplicates raw guild names into fetch targets and invalid names."""
    if isinstance(guild_names, str | bytes):
        raise ValueError("guild_names must be a sequence of guild names")

    valid_targets: list[WatchedGuildTarget] = []
    invalid_names: list[str] = []
    seen_keys: set[str] = set()
    seen_invalid: set[str] = set()

    for raw_name in guild_names:
        try:
            canonical_name = normalize_classicrank_guild_path_name(raw_name=raw_name)
        except ClassicRankGuildPathNameError as err:
            if err.reason == "not_a_string":
                continue
            stripped = raw_name.strip()
            if stripped and stripped not in seen_invalid:
                seen_invalid.add(stripped)
                invalid_names.append(stripped)
            continue

        normalized_key = normalize_classicrank_guild_name_key(name=canonical_name)
        if not normalized_key or normalized_key in seen_keys:
            continue
        seen_keys.add(normalized_key)
        valid_targets.append(
            WatchedGuildTarget(
                world=world,
                name=canonical_name,
                normalized_name=normalized_key,
            )
        )

    return valid_targets, invalid_names


def _validate_fetched_guild_matches_target(
    *,
    fetched_guild: ClassicRankGuild,
    target: WatchedGuildTarget,
) -> ClassicRankError | None:
    """Returns an `INVALID_RESPONSE` error when ClassicRank returns a mismatched world or guild identity."""
    try:
        resolved_world = normalize_classicrank_world(world=fetched_guild.world)
    except ValueError:
        resolved_world = ""
    if resolved_world != target.world:
        logger.warning(
            "ClassicRank returned unexpected world %r while capturing guild %r (%s)",
            fetched_guild.world,
            target.name,
            target.world,
        )
        return ClassicRankError.invalid_response(reason="world_mismatch")

    try:
        canonical_name = normalize_classicrank_guild_path_name(raw_name=fetched_guild.name)
    except ClassicRankGuildPathNameError as err:
        logger.warning(
            "ClassicRank returned invalid canonical guild name (%s) while capturing %r (%s)",
            err.reason,
            target.name,
            target.world,
        )
        return ClassicRankError.invalid_response(reason="invalid_guild_name")

    if normalize_classicrank_guild_name_key(name=canonical_name) != target.normalized_name:
        logger.warning(
            "ClassicRank returned mismatched guild %r while capturing %r (%s)",
            canonical_name,
            target.name,
            target.world,
        )
        return ClassicRankError.invalid_response(reason="guild_name_mismatch")

    return None


def _select_effective_prior_snapshot(
    *,
    watched_guild: ServerGuildRosterWatchGuild,
    today_snapshot: ClassicRankGuildRosterSnapshotRecord,
    prior_daily_snapshot: ClassicRankGuildRosterSnapshotRecord | None,
    baseline_snapshot: ClassicRankGuildRosterSnapshotRecord | None,
    utc_day: date,
) -> _PriorSnapshotSelection:
    """Selects the prior snapshot for diffing while keeping per-server registration baselines isolated."""
    # Refuse to diff without a baseline row so we never emit retroactive departures from before registration.
    if baseline_snapshot is None:
        logger.warning(
            "Skipping departure diff for guild %s in server %s: baseline snapshot %s not found",
            watched_guild.guild_name,
            watched_guild.server_id,
            watched_guild.baseline_snapshot_id,
        )
        return _PriorSnapshotSelection(outcome=_PriorSnapshotOutcome.INVALID)

    # Defensively verify world, guild key, and UTC day when callers inject snapshot maps.
    if (
        today_snapshot.world != watched_guild.world
        or today_snapshot.normalized_guild_name != watched_guild.normalized_guild_name
        or today_snapshot.utc_day != utc_day
    ):
        logger.warning(
            "Skipping departure diff for guild %s in server %s: today's snapshot does not match target",
            watched_guild.guild_name,
            watched_guild.server_id,
        )
        return _PriorSnapshotSelection(outcome=_PriorSnapshotOutcome.INVALID)

    if (
        baseline_snapshot.world != watched_guild.world
        or baseline_snapshot.normalized_guild_name != watched_guild.normalized_guild_name
    ):
        logger.warning(
            "Skipping departure diff for guild %s in server %s: baseline snapshot %s does not match target",
            watched_guild.guild_name,
            watched_guild.server_id,
            watched_guild.baseline_snapshot_id,
        )
        return _PriorSnapshotSelection(outcome=_PriorSnapshotOutcome.INVALID)

    today_captured_at = ensure_utc_datetime(today_snapshot.captured_at)
    baseline_captured_at = ensure_utc_datetime(baseline_snapshot.captured_at)

    # Server registered at or after today's shared daily snapshot was taken; wait for tomorrow's run.
    if today_captured_at <= baseline_captured_at:
        return _PriorSnapshotSelection(outcome=_PriorSnapshotOutcome.LATE_BASELINE)

    # Prefer the most recent prior daily snapshot only if it is strictly newer than this server's baseline.
    if prior_daily_snapshot is not None:
        prior_captured_at = ensure_utc_datetime(prior_daily_snapshot.captured_at)
        prior_matches_guild = (
            prior_daily_snapshot.world == watched_guild.world
            and prior_daily_snapshot.normalized_guild_name == watched_guild.normalized_guild_name
        )
        if (
            prior_matches_guild
            and prior_daily_snapshot.utc_day < utc_day
            and prior_captured_at < today_captured_at
            and prior_captured_at > baseline_captured_at
        ):
            return _PriorSnapshotSelection(
                outcome=_PriorSnapshotOutcome.SELECTED,
                snapshot=prior_daily_snapshot,
            )

    # First check after registration (including mid-day registrations after an earlier shared daily snapshot).
    return _PriorSnapshotSelection(
        outcome=_PriorSnapshotOutcome.SELECTED,
        snapshot=baseline_snapshot,
    )


def _build_registered_character_owner_map(*, registered_rows: Sequence[UserCharacter]) -> dict[str, int]:
    """Maps stripped NFC-normalized character names to owning Discord user IDs (first-seen wins)."""
    owner_map: dict[str, int] = {}
    for row in registered_rows:
        clean_name = normalize_classicrank_character_name(name=row.name)
        if clean_name is None:
            continue
        char_key = normalize_classicrank_character_name_key(name=clean_name)
        if char_key and char_key not in owner_map:
            owner_map[char_key] = row.user_id
    return owner_map


def resolve_guild_roster_watch_context(
    *,
    curr_time: datetime | None,
    utc_day: date | None,
    world: str,
) -> GuildRosterWatchContext:
    """Resolves and validates UTC timestamp, UTC target date, and normalized world."""
    resolved_now = resolve_now(curr_time=curr_time)
    target_day = _resolve_target_day(curr_time=resolved_now, utc_day=utc_day)
    normalized_world = normalize_classicrank_world(world=world)
    return GuildRosterWatchContext(
        curr_time=resolved_now,
        utc_day=target_day,
        world=normalized_world,
    )


def normalize_missing_guild_keys(*, missing_guild_keys: Collection[str]) -> set[str]:
    """Normalizes missing (404) guild keys into stripped case-insensitive NFC lookup strings."""
    if isinstance(missing_guild_keys, str | bytes):
        raise ValueError("missing_guild_keys must be a collection of guild names or keys")
    keys: set[str] = set()
    for raw_key in missing_guild_keys:
        clean_name = normalize_classicrank_guild_name(name=raw_key)
        if clean_name is None:
            continue
        normalized = normalize_classicrank_guild_name_key(name=clean_name)
        if normalized:
            keys.add(normalized)
    return keys


def collect_watched_guild_targets(
    *,
    configs: Sequence[ServerGuildRosterWatchConfig],
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> list[WatchedGuildTarget]:
    """Deduplicates watched guilds for `world` across active server configs while preserving order."""
    normalized_world = normalize_classicrank_world(world=world)
    targets: list[WatchedGuildTarget] = []
    seen_keys: set[str] = set()
    for cfg in configs:
        for row in cfg.guilds:
            if row.world != normalized_world:
                continue
            key = normalize_classicrank_guild_name_key(name=row.normalized_guild_name)
            if not key or key in seen_keys:
                continue
            seen_keys.add(key)
            targets.append(
                WatchedGuildTarget(
                    world=normalized_world,
                    name=row.guild_name,
                    normalized_name=key,
                )
            )
    return targets


async def capture_daily_guild_rosters(
    *,
    curr_time: datetime | None = None,
    utc_day: date | None = None,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    client: ClassicRankClient | None = None,
    guild_names: Sequence[str] | None = None,
    active_configs: Sequence[ServerGuildRosterWatchConfig] | None = None,
) -> GuildRosterCaptureResult:
    """Fetches deduplicated watched guilds from ClassicRank and persists daily snapshots."""
    ctx = resolve_guild_roster_watch_context(curr_time=curr_time, utc_day=utc_day, world=world)

    # Phase 1: Build a deduplicated list of path-safe guilds to fetch across all active servers.
    if guild_names is not None:
        valid_targets, invalid_names = _deduplicate_raw_guild_targets(guild_names=guild_names, world=ctx.world)
    else:
        configs = active_configs if active_configs is not None else await get_active_guild_roster_watch_configs()
        raw_targets = collect_watched_guild_targets(configs=configs, world=ctx.world)
        valid_targets, invalid_names = _deduplicate_raw_guild_targets(
            guild_names=[target.name for target in raw_targets],
            world=ctx.world,
        )

    total_guilds = len(valid_targets) + len(invalid_names)
    if not valid_targets:
        return GuildRosterCaptureResult(
            utc_day=ctx.utc_day,
            captured_at=ctx.curr_time,
            total_guilds=total_guilds,
            persisted_count=0,
            invalid_guild_names=tuple(invalid_names),
        )

    # Phase 2: Fetch each unique guild sequentially with >= 1s pacing to stay under 60 req/min.
    cr_client = client if client is not None else get_classicrank_client()
    captured_keys: list[str] = []
    missing_keys: list[str] = []
    missing_names: list[str] = []
    failed_keys: list[str] = []
    failed_names: list[str] = []
    persisted_count = 0
    # Track the highest-priority capture failure (AUTH_FAILED / RATE_LIMITED override earlier transient errors).
    capture_error: ClassicRankError | None = None

    for index, target in enumerate(valid_targets):
        if index > 0:
            await cr_client.sleep_read_pace()

        try:
            fetched_guild = await cr_client.fetch_guild(name=target.name, world=ctx.world)
        except ClassicRankError as err:
            if err.code is ClassicRankErrorCode.NOT_FOUND:
                # Never clear or overwrite prior snapshots when ClassicRank returns 404 for a guild.
                missing_keys.append(target.normalized_name)
                missing_names.append(target.name)
                continue
            if err.code is ClassicRankErrorCode.INVALID_NAME:
                logger.warning(
                    "Skipping invalid guild name %r (%s) during daily guild roster capture: %s",
                    target.name,
                    ctx.world,
                    err.context.reason,
                )
                invalid_names.append(target.name)
                continue
            if err.code in (ClassicRankErrorCode.AUTH_FAILED, ClassicRankErrorCode.RATE_LIMITED):
                log_fn = logger.error if err.code is ClassicRankErrorCode.AUTH_FAILED else logger.warning
                log_fn(
                    "Daily guild roster capture halted on %s (%s) at guild %r (status=%s, reason=%s, retry_after=%s)",
                    err.code.value,
                    ctx.world,
                    target.name,
                    err.context.status_code,
                    err.context.reason,
                    err.context.retry_after_seconds,
                )
                capture_error = err
                # Mark the current guild and every unfetched guild as failed so callers know the pass is incomplete.
                for remaining in valid_targets[index:]:
                    failed_keys.append(remaining.normalized_name)
                    failed_names.append(remaining.name)
                break

            logger.warning(
                "Daily guild roster capture failed transiently (%s) for %r (%s, status=%s, reason=%s)",
                err.code.value,
                target.name,
                ctx.world,
                err.context.status_code,
                err.context.reason,
            )
            failed_keys.append(target.normalized_name)
            failed_names.append(target.name)
            if capture_error is None:
                capture_error = err
            continue

        # Validate returned world and canonical identity before updating stored metadata or snapshots.
        mismatch_error = _validate_fetched_guild_matches_target(fetched_guild=fetched_guild, target=target)
        if mismatch_error is not None:
            failed_keys.append(target.normalized_name)
            failed_names.append(target.name)
            if capture_error is None:
                capture_error = mismatch_error
            continue

        # Phase 3: Persist full guild metadata, latest roster, and today's immutable daily snapshot.
        saved_snapshot = await record_classicrank_guild_daily_snapshot(
            guild=fetched_guild,
            utc_day=ctx.utc_day,
            curr_time=ctx.curr_time,
        )
        captured_keys.append(target.normalized_name)
        if saved_snapshot is not None:
            persisted_count += 1

    if capture_error is None:
        logger.info(
            "Captured daily ClassicRank guild rosters for %s (%s): total=%d, persisted=%d, missing=%d, invalid=%d",
            ctx.utc_day.isoformat(),
            ctx.world,
            total_guilds,
            persisted_count,
            len(missing_keys),
            len(invalid_names),
        )

    return GuildRosterCaptureResult(
        utc_day=ctx.utc_day,
        captured_at=ctx.curr_time,
        total_guilds=total_guilds,
        persisted_count=persisted_count,
        captured_guild_keys=tuple(captured_keys),
        missing_guild_keys=tuple(missing_keys),
        missing_guild_names=tuple(missing_names),
        invalid_guild_names=tuple(invalid_names),
        failed_guild_keys=tuple(failed_keys),
        failed_guild_names=tuple(failed_names),
        error=capture_error,
    )


async def compute_guild_roster_departures(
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
) -> GuildRosterWatchDiff:
    """Computes departed characters and 404 guild notices for one server using isolated baselines."""
    ctx = resolve_guild_roster_watch_context(curr_time=curr_time, utc_day=utc_day, world=world)
    if config.server_id != guild.id:
        raise ValueError("config.server_id must match guild.id")

    missing_keys = normalize_missing_guild_keys(missing_guild_keys=missing_guild_keys)
    watched_guilds = [row for row in config.guilds if row.world == ctx.world]
    if not watched_guilds:
        return GuildRosterWatchDiff(server_id=guild.id, utc_day=ctx.utc_day)

    # Phase 1: Load today's shared daily snapshots first; skip prior/baseline queries when none are present.
    watched_keys = [row.normalized_guild_name for row in watched_guilds]
    resolved_today = (
        dict(today_snapshots)
        if today_snapshots is not None
        else await get_classicrank_guild_daily_snapshots_for_day(
            normalized_guild_names=watched_keys,
            utc_day=ctx.utc_day,
            world=ctx.world,
        )
    )
    present_today_guilds = [row for row in watched_guilds if row.normalized_guild_name in resolved_today]

    resolved_prior_daily: dict[str, ClassicRankGuildRosterSnapshotRecord] = {}
    resolved_baselines: dict[int, ClassicRankGuildRosterSnapshotRecord] = {}
    if present_today_guilds:
        resolved_prior_daily = (
            dict(prior_daily_snapshots)
            if prior_daily_snapshots is not None
            else await get_latest_prior_classicrank_guild_daily_snapshots(
                normalized_guild_names=[row.normalized_guild_name for row in present_today_guilds],
                before_day=ctx.utc_day,
                world=ctx.world,
            )
        )
        resolved_baselines = (
            dict(baseline_snapshots)
            if baseline_snapshots is not None
            else await get_classicrank_guild_roster_snapshots_by_ids(
                snapshot_ids=[row.baseline_snapshot_id for row in present_today_guilds],
            )
        )

    # Phase 2: Diff each guild against its effective prior snapshot (ignoring probably_left flags).
    raw_departures: list[tuple[str, str, str]] = []
    evaluated_guild_names: list[str] = []
    missing_guild_names: list[str] = []
    seen_missing_keys: set[str] = set()
    skipped_guild_names: list[str] = []
    oldest_captured_at: datetime | None = None

    for watched_guild in watched_guilds:
        guild_key = watched_guild.normalized_guild_name
        today_snapshot = resolved_today.get(guild_key)
        if today_snapshot is None:
            if guild_key in missing_keys:
                if guild_key not in seen_missing_keys:
                    seen_missing_keys.add(guild_key)
                    missing_guild_names.append(watched_guild.guild_name)
                continue
            # Treat legacy non-path-safe guild rows as non-blocking so quiet days do not retry endlessly.
            try:
                normalize_classicrank_guild_path_name(raw_name=watched_guild.guild_name)
            except ClassicRankGuildPathNameError as err:
                logger.warning(
                    "Skipping legacy non-path-safe guild %r in server %s during departure diff: %s",
                    watched_guild.guild_name,
                    watched_guild.server_id,
                    err.reason,
                )
                continue
            skipped_guild_names.append(watched_guild.guild_name)
            continue

        # Select and validate the prior snapshot before counting this guild as evaluated or using its timestamp.
        selection = _select_effective_prior_snapshot(
            watched_guild=watched_guild,
            today_snapshot=today_snapshot,
            prior_daily_snapshot=resolved_prior_daily.get(guild_key),
            baseline_snapshot=resolved_baselines.get(watched_guild.baseline_snapshot_id),
            utc_day=ctx.utc_day,
        )
        # Intentional late registration is a clean no-op, whereas missing/invalid snapshots must defer completion.
        if selection.outcome is _PriorSnapshotOutcome.LATE_BASELINE:
            continue
        if selection.outcome is _PriorSnapshotOutcome.INVALID or selection.snapshot is None:
            skipped_guild_names.append(watched_guild.guild_name)
            continue
        prior_snapshot = selection.snapshot

        evaluated_guild_names.append(watched_guild.guild_name)
        captured_at_utc = ensure_utc_datetime(today_snapshot.captured_at)
        if oldest_captured_at is None or captured_at_utc < oldest_captured_at:
            oldest_captured_at = captured_at_utc

        # Normalize both snapshots the same way (strip/collapse + NFC + casefold) so whitespace/format chars match.
        today_member_keys: set[str] = set()
        for raw_name in today_snapshot.member_names:
            clean_today = normalize_classicrank_character_name(name=raw_name)
            if clean_today is None:
                continue
            member_key = normalize_classicrank_character_name_key(name=clean_today)
            if member_key:
                today_member_keys.add(member_key)

        seen_prior_keys: set[str] = set()
        for raw_name in prior_snapshot.member_names:
            clean_name = normalize_classicrank_character_name(name=raw_name)
            if clean_name is None:
                continue
            member_key = normalize_classicrank_character_name_key(name=clean_name)
            if not member_key or member_key in seen_prior_keys:
                continue
            seen_prior_keys.add(member_key)
            if member_key not in today_member_keys:
                raw_departures.append((clean_name, member_key, watched_guild.guild_name))

    # Phase 3: Link departed characters to registered Discord users (including users who left the server).
    departures: list[DepartedGuildMember] = []
    if raw_departures:
        all_characters = registered_rows if registered_rows is not None else await get_all_user_characters()
        owner_map = _build_registered_character_owner_map(registered_rows=all_characters)
        matched_user_ids = list(
            dict.fromkeys(owner_map[member_key] for _, member_key, _ in raw_departures if member_key in owner_map)
        )
        display_names = (
            await resolve_display_names(guild=guild, bot=bot, user_ids=matched_user_ids) if matched_user_ids else {}
        )
        for char_name, member_key, guild_name in raw_departures:
            owner_id = owner_map.get(member_key)
            owner_display_name = display_names.get(str(owner_id)) if owner_id is not None else None
            departures.append(
                DepartedGuildMember(
                    character_name=char_name,
                    guild_name=guild_name,
                    user_id=owner_id,
                    user_display_name=owner_display_name,
                )
            )
        departures.sort(
            key=lambda entry: (
                entry.guild_name.casefold(),
                entry.character_name.casefold(),
                entry.guild_name,
                entry.character_name,
            )
        )

    missing_guild_names.sort(key=lambda name: (name.casefold(), name))
    return GuildRosterWatchDiff(
        server_id=guild.id,
        utc_day=ctx.utc_day,
        departures=tuple(departures),
        missing_guild_names=tuple(missing_guild_names),
        evaluated_guild_names=tuple(evaluated_guild_names),
        skipped_guild_names=tuple(skipped_guild_names),
        source_captured_at=oldest_captured_at,
    )
