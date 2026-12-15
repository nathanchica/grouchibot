from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from typing import Final, Self

import discord
from pydantic import BaseModel, ConfigDict, field_serializer

from data.metrics.constants import (
    CMD_AUTOCOMPLETE_PREFIX,
    CMD_MENTION_PREFIX,
    CMD_SLASH_PREFIX,
    GLOBAL_METRIC_SERVER_ID,
    LATENCY_BUCKET_ORDER,
    LATENCY_MENTION_PREFIX,
    LATENCY_SLASH_PREFIX,
    MetricActorType,
    MetricName,
    MetricOutcome,
    MetricUserType,
    mention_command_metric_key,
    merge_actor_types,
)
from data.metrics.models import UsageDailySnapshot
from data.metrics.mutations import record_daily_guild_snapshots
from data.metrics.queries import (
    get_domain_usage_totals,
    get_usage_actor_days,
    get_usage_counter_totals,
    get_usage_snapshots,
)
from data.metrics.types import ActorDayRecord, DomainUsageTotals, GuildSnapshotInput
from data.server_config.cache import peek_cached_server_config
from data.server_config.models import ServerConfig
from services.common import resolve_now
from services.context import GuildContext, UserTarget
from utils.metrics import increment_metric
from utils.perms import has_member_role_data, has_moderate_members_permission, is_server_admin

WEBHOOK_REPORT_COLOR: Final[int] = 0x00FFFF
WEBHOOK_REPORT_USERNAME: Final[str] = "Grouchibot Metrics"
_REPORT_MODEL_CONFIG: Final[ConfigDict] = ConfigDict(frozen=True, extra="forbid")


class ReportUserTypeFilter(StrEnum):
    """Supported user-type filters for metrics reporting."""

    ALL = "all"
    REGULAR = "regular"
    ADMIN = "admin"
    NON_SYSTEM = "non_system"


def parse_report_user_type_filter(*, raw: str) -> ReportUserTypeFilter:
    """Parses a CLI/report user-type filter string (accepting `non-system` or `non_system`)."""
    normalized = raw.strip().lower().replace("-", "_")
    try:
        return ReportUserTypeFilter(normalized)
    except ValueError as err:
        valid = ", ".join(("all", "regular", "admin", "non-system"))
        raise ValueError(f"Invalid user-type filter {raw!r}; expected one of: {valid}.") from err


def resolve_metric_user_type(
    *,
    guild_id: int | None,
    user: object,
    config: ServerConfig | None = None,
) -> MetricUserType:
    """Classifies a Discord actor as `admin`, `regular`, or `unknown` with zero DB I/O."""
    if guild_id is None or user is None:
        return MetricUserType.UNKNOWN

    has_roles = has_member_role_data(user=user)
    has_perms = getattr(user, "guild_permissions", None) is not None
    if not has_roles and not has_perms:
        return MetricUserType.UNKNOWN

    resolved_config = config if config is not None else peek_cached_server_config(server_id=guild_id)
    if resolved_config is not None:
        is_admin = is_server_admin(user=user, admin_role_ids=resolved_config.admin_role_ids)
    else:
        is_admin = has_moderate_members_permission(user=user)
    return MetricUserType.ADMIN if is_admin else MetricUserType.REGULAR


def record_user_scoped_metric(
    *,
    metric_key: MetricName,
    user: UserTarget,
    ctx: GuildContext | None,
    delta: int = 1,
) -> None:
    """Records a user-scoped counter metric against `ctx.guild_id`, or `GLOBAL_METRIC_SERVER_ID` outside a guild."""
    if ctx is not None:
        increment_metric(
            server_id=ctx.guild_id,
            metric_key=metric_key,
            user_type=resolve_metric_user_type(guild_id=ctx.guild_id, user=user),
            delta=delta,
        )
        return
    increment_metric(
        server_id=GLOBAL_METRIC_SERVER_ID,
        metric_key=metric_key,
        user_type=MetricUserType.REGULAR,
        delta=delta,
    )


def to_metric_actor_type(*, user_type: MetricUserType) -> MetricActorType:
    """Converts a `MetricUserType` into its `MetricActorType` equivalent."""
    if user_type is MetricUserType.ADMIN:
        return MetricActorType.ADMIN
    if user_type is MetricUserType.REGULAR:
        return MetricActorType.REGULAR
    return MetricActorType.UNKNOWN


async def capture_bot_guild_snapshots(
    *,
    bot: discord.Client,
    day: date,
    curr_time: datetime | None = None,
) -> int | None:
    """Captures daily guild member reach and party/config snapshots for all joined guilds."""
    is_ready = getattr(bot, "is_ready", None)
    if callable(is_ready) and is_ready() is False:
        return None
    guilds = [
        GuildSnapshotInput(
            server_id=guild.id,
            member_count=max(0, int(getattr(guild, "member_count", 0) or 0)),
        )
        for guild in getattr(bot, "guilds", ())
        if isinstance(getattr(guild, "id", None), int) and guild.id > 0
    ]
    if not guilds:
        return 0
    return await record_daily_guild_snapshots(
        day=day,
        guilds=guilds,
        curr_time=resolve_now(curr_time=curr_time),
    )


class TopCommandEntry(BaseModel):
    """Ranked command count entry in `ActivityMetrics`."""

    model_config = _REPORT_MODEL_CONFIG

    command: str
    count: int


class EngagementMetrics(BaseModel):
    """Daily/weekly/monthly active user and retention metrics."""

    model_config = _REPORT_MODEL_CONFIG

    unique_active_users: int
    admin_active_users: int
    regular_active_users: int
    unknown_active_users: int
    avg_dau: float
    peak_dau: int
    wau: int
    mau: int
    stickiness_pct: float | None
    d7_retention_pct: float | None
    wow_retention_pct: float | None

    @field_serializer("avg_dau")
    def _serialize_avg_dau(self, value: float) -> float:
        return round(value, 4)

    @field_serializer("stickiness_pct", "d7_retention_pct", "wow_retention_pct")
    def _serialize_pct(self, value: float | None) -> float | None:
        return None if value is None else round(value, 2)


class ActivityMetrics(BaseModel):
    """Command, autocomplete, interactive UI, and reaction activity metrics."""

    model_config = _REPORT_MODEL_CONFIG

    slash_commands_ok: int
    mention_commands_ok: int
    total_commands_ok: int
    autocomplete_ok: int
    autocomplete_restricted: int
    autocomplete_error: int
    ui_components: int
    ui_modals: int
    ui_restricted: int
    ui_caller_denied: int
    commands_rejected: int
    commands_restricted: int
    commands_unknown: int
    commands_error: int
    command_success_rate_pct: float | None
    top_commands: tuple[TopCommandEntry, ...]
    reaction_fame_joins: int
    reaction_fame_raises: int
    reaction_fame_drops: int

    @field_serializer("command_success_rate_pct")
    def _serialize_pct(self, value: float | None) -> float | None:
        return None if value is None else round(value, 2)


class EfficiencyMetrics(BaseModel):
    """Latency, cache hit rate, reaction fast-path, debouncer, and DB retry metrics."""

    model_config = _REPORT_MODEL_CONFIG

    latency_buckets: dict[str, int]
    latency_under_250ms_pct: float | None
    server_config_cache_hit_pct: float | None
    server_config_cache_total: int
    user_timeout_cache_hit_pct: float | None
    user_timeout_cache_total: int
    avatar_cache_hit_pct: float | None
    avatar_cache_total: int
    reaction_fast_path_dropped: int
    reaction_fast_path_passed: int
    reaction_fast_path_drop_pct: float | None
    debouncer_edits_scheduled: int
    debouncer_edits_coalesced: int
    debouncer_edits_sent: int
    debouncer_reduction_pct: float | None
    db_retries_operations: int
    db_retries_attempted: int
    db_retries_recovered: int
    db_retries_exhausted: int
    mention_idempotency_deduplicated: int
    fame_reaction_duplicates_blocked: int

    @field_serializer(
        "latency_under_250ms_pct",
        "server_config_cache_hit_pct",
        "user_timeout_cache_hit_pct",
        "avatar_cache_hit_pct",
        "reaction_fast_path_drop_pct",
        "debouncer_reduction_pct",
    )
    def _serialize_pct(self, value: float | None) -> float | None:
        return None if value is None else round(value, 2)


class LifecycleMetrics(BaseModel):
    """Domain lifecycle event counter totals."""

    model_config = _REPORT_MODEL_CONFIG

    party_created: int
    party_deleted: int
    party_member_joined: int
    party_member_joined_temporary: int
    party_member_joined_permanent: int
    party_member_left: int
    party_member_added: int
    party_member_removed: int
    party_member_moved: int
    party_temp_expired_swept: int
    timeout_created: int
    timeout_cancelled: int


class SnapshotSummary(BaseModel):
    """Latest daily guild snapshot totals over the reporting window."""

    model_config = _REPORT_MODEL_CONFIG

    latest_snapshot_day: date | None
    latest_guild_count: int
    latest_member_reach: int
    latest_active_parties: int
    latest_active_party_members: int
    latest_custom_config_guilds: int


class DomainTotalsSummary(BaseModel):
    """Serializable fame and party domain totals over the reporting window."""

    model_config = _REPORT_MODEL_CONFIG

    fame_transactions_by_source: dict[str, int]
    unique_fame_givers: int
    unique_fame_receivers: int
    fame_messages_created: int
    avg_fame_message_joins: float
    active_parties_by_category: dict[str, int]
    active_party_members: int

    @field_serializer("avg_fame_message_joins")
    def _serialize_avg_joins(self, value: float) -> float:
        return round(value, 2)

    @classmethod
    def from_domain_totals(cls, totals: DomainUsageTotals) -> Self:
        """Builds a `DomainTotalsSummary` from a data-layer `DomainUsageTotals`."""
        return cls(
            fame_transactions_by_source=dict(totals.fame_transactions_by_source),
            unique_fame_givers=totals.unique_fame_givers,
            unique_fame_receivers=totals.unique_fame_receivers,
            fame_messages_created=totals.fame_messages_created,
            avg_fame_message_joins=totals.avg_fame_message_joins,
            active_parties_by_category=dict(totals.active_parties_by_category),
            active_party_members=totals.active_party_members,
        )


class UsageReport(BaseModel):
    """Aggregated usage, engagement, efficiency, and reliability report over a UTC day range."""

    model_config = _REPORT_MODEL_CONFIG

    start_day: date
    end_day: date
    user_type_filter: ReportUserTypeFilter
    server_id: int | None
    engagement: EngagementMetrics
    activity: ActivityMetrics
    efficiency: EfficiencyMetrics
    lifecycle: LifecycleMetrics
    snapshots: SnapshotSummary
    domain_totals: DomainTotalsSummary


def _pct(*, numerator: int | float, denominator: int | float) -> float | None:
    if denominator <= 0:
        return None
    return max(0.0, min(100.0, (float(numerator) / float(denominator)) * 100.0))


def _compute_actor_metrics(
    *,
    actors: Sequence[ActorDayRecord],
    start_day: date,
    end_day: date,
) -> EngagementMetrics:
    users_by_day: dict[date, set[int]] = defaultdict(set)
    distinct_users: set[int] = set()
    user_type_by_user: dict[int, MetricActorType] = {}

    for row in actors:
        users_by_day[row.day].add(row.user_id)
        if start_day <= row.day <= end_day:
            distinct_users.add(row.user_id)
            existing = user_type_by_user.get(row.user_id)
            user_type_by_user[row.user_id] = (
                row.user_type if existing is None else merge_actor_types(existing=existing, incoming=row.user_type)
            )

    admin_users = sum(1 for ut in user_type_by_user.values() if ut is MetricActorType.ADMIN)
    regular_users = sum(1 for ut in user_type_by_user.values() if ut is MetricActorType.REGULAR)
    unknown_users = sum(1 for ut in user_type_by_user.values() if ut is MetricActorType.UNKNOWN)

    total_days = (end_day - start_day).days + 1
    daily_counts = [len(users_by_day.get(start_day + timedelta(days=offset), ())) for offset in range(total_days)]
    avg_dau = sum(daily_counts) / total_days if total_days > 0 else 0.0
    peak_dau = max(daily_counts, default=0)

    wau_start = end_day - timedelta(days=6)
    mau_start = end_day - timedelta(days=29)
    wau_users = {uid for day, uids in users_by_day.items() if wau_start <= day <= end_day for uid in uids}
    mau_users = {uid for day, uids in users_by_day.items() if mau_start <= day <= end_day for uid in uids}
    mau_daily_counts = [len(users_by_day.get(mau_start + timedelta(days=offset), ())) for offset in range(30)]
    mau_avg_dau = sum(mau_daily_counts) / 30.0
    stickiness_pct = _pct(numerator=mau_avg_dau, denominator=len(mau_users))

    d7_eligible_total = 0
    d7_retained_total = 0
    cohort_start = start_day - timedelta(days=7)
    cohort_end = end_day - timedelta(days=7)
    cohort_days = (cohort_end - cohort_start).days + 1
    for offset in range(cohort_days):
        cohort_day = cohort_start + timedelta(days=offset)
        base_users = users_by_day.get(cohort_day)
        if not base_users:
            continue
        target_day = cohort_day + timedelta(days=7)
        d7_eligible_total += len(base_users)
        d7_retained_total += len(base_users & users_by_day.get(target_day, set()))
    d7_retention_pct = _pct(numerator=d7_retained_total, denominator=d7_eligible_total)

    prior_start = end_day - timedelta(days=13)
    prior_end = end_day - timedelta(days=7)
    prior_users = {uid for day, uids in users_by_day.items() if prior_start <= day <= prior_end for uid in uids}
    wow_retention_pct = _pct(numerator=len(prior_users & wau_users), denominator=len(prior_users))

    return EngagementMetrics(
        unique_active_users=len(distinct_users),
        admin_active_users=admin_users,
        regular_active_users=regular_users,
        unknown_active_users=unknown_users,
        avg_dau=avg_dau,
        peak_dau=peak_dau,
        wau=len(wau_users),
        mau=len(mau_users),
        stickiness_pct=stickiness_pct,
        d7_retention_pct=d7_retention_pct,
        wow_retention_pct=wow_retention_pct,
    )


def _aggregate_counter_metrics(
    *,
    totals_by_key: Mapping[str, int],
    include_system_metrics: bool = True,
) -> tuple[ActivityMetrics, EfficiencyMetrics, LifecycleMetrics]:
    slash_ok = 0
    mention_ok = 0
    autocomplete_ok = 0
    autocomplete_restricted = 0
    autocomplete_error = 0
    commands_rejected = 0
    commands_restricted = 0
    commands_unknown = totals_by_key.get(
        mention_command_metric_key(command="unknown", outcome=MetricOutcome.NOT_FOUND),
        0,
    )
    commands_error = 0
    command_counts: dict[str, int] = defaultdict(int)
    latency_counts: dict[str, int] = dict.fromkeys(LATENCY_BUCKET_ORDER, 0)

    for key, count in totals_by_key.items():
        if key.startswith(CMD_SLASH_PREFIX):
            if key.endswith(f".{MetricOutcome.OK.value}"):
                slash_ok += count
                cmd_name = key[len(CMD_SLASH_PREFIX) : -(len(MetricOutcome.OK.value) + 1)]
                command_counts[f"slash:{cmd_name}"] += count
            elif key.endswith(f".{MetricOutcome.REJECTED.value}"):
                commands_rejected += count
            elif key.endswith(f".{MetricOutcome.RESTRICTED.value}"):
                commands_restricted += count
            elif key.endswith((f".{MetricOutcome.DB_ERROR.value}", f".{MetricOutcome.ERROR.value}")):
                commands_error += count
        elif key.startswith(CMD_MENTION_PREFIX):
            if key.endswith(f".{MetricOutcome.OK.value}"):
                mention_ok += count
                cmd_name = key[len(CMD_MENTION_PREFIX) : -(len(MetricOutcome.OK.value) + 1)]
                command_counts[f"mention:{cmd_name}"] += count
            elif key.endswith(f".{MetricOutcome.REJECTED.value}"):
                commands_rejected += count
            elif key.endswith(f".{MetricOutcome.RESTRICTED.value}"):
                commands_restricted += count
            elif key.endswith((f".{MetricOutcome.DB_ERROR.value}", f".{MetricOutcome.ERROR.value}")):
                commands_error += count
        elif key.startswith(CMD_AUTOCOMPLETE_PREFIX):
            if key.endswith(f".{MetricOutcome.OK.value}"):
                autocomplete_ok += count
            elif key.endswith(f".{MetricOutcome.RESTRICTED.value}"):
                autocomplete_restricted += count
            elif key.endswith((f".{MetricOutcome.DB_ERROR.value}", f".{MetricOutcome.ERROR.value}")):
                autocomplete_error += count
        elif key.startswith((f"{LATENCY_SLASH_PREFIX}.", f"{LATENCY_MENTION_PREFIX}.")):
            bucket = key.rsplit(".", maxsplit=1)[-1]
            if bucket in latency_counts:
                latency_counts[bucket] += count

    total_cmd_ok = slash_ok + mention_ok
    command_success_rate_pct = _pct(numerator=total_cmd_ok, denominator=total_cmd_ok + commands_error)
    top_commands = tuple(
        TopCommandEntry(command=cmd, count=cnt)
        for cmd, cnt in sorted(command_counts.items(), key=lambda item: (-item[1], item[0]))[:10]
    )

    total_latency = sum(latency_counts.values())
    under_250ms = latency_counts["lt_100ms"] + latency_counts["100_250ms"]
    latency_under_250ms_pct = _pct(numerator=under_250ms, denominator=total_latency)

    reaction_joins = totals_by_key.get(MetricName.REACTION_FAME_JOIN_APPLIED, 0)
    reaction_raises = totals_by_key.get(MetricName.REACTION_FAME_GENERAL_RAISE, 0)
    reaction_drops = totals_by_key.get(MetricName.REACTION_FAME_GENERAL_DROP, 0)
    reaction_fast_dropped = totals_by_key.get(MetricName.REACTION_FAST_PATH_DROPPED, 0)
    reaction_fast_passed = totals_by_key.get(MetricName.REACTION_FAST_PATH_PASSED, 0)
    reaction_fast_total = reaction_fast_dropped + reaction_fast_passed

    cfg_hits = totals_by_key.get(MetricName.CACHE_SERVER_CONFIG_HIT, 0)
    cfg_misses = totals_by_key.get(MetricName.CACHE_SERVER_CONFIG_MISS, 0)
    cfg_total = cfg_hits + cfg_misses

    to_hits = totals_by_key.get(MetricName.CACHE_USER_TIMEOUT_HIT, 0)
    to_misses = totals_by_key.get(MetricName.CACHE_USER_TIMEOUT_MISS, 0)
    to_total = to_hits + to_misses

    av_hits = totals_by_key.get(MetricName.CACHE_AVATAR_HIT, 0)
    av_misses = totals_by_key.get(MetricName.CACHE_AVATAR_MISS, 0)
    av_total = av_hits + av_misses

    deb_scheduled = totals_by_key.get(MetricName.DEBOUNCER_FAME_EDIT_SCHEDULED, 0)
    deb_coalesced = totals_by_key.get(MetricName.DEBOUNCER_FAME_EDIT_COALESCED, 0)
    deb_sent = totals_by_key.get(MetricName.DEBOUNCER_FAME_EDIT_SENT_OK, 0) + totals_by_key.get(
        MetricName.DEBOUNCER_FAME_EDIT_SENT_ERROR, 0
    )

    activity = ActivityMetrics(
        slash_commands_ok=slash_ok,
        mention_commands_ok=mention_ok,
        total_commands_ok=total_cmd_ok,
        autocomplete_ok=autocomplete_ok,
        autocomplete_restricted=autocomplete_restricted,
        autocomplete_error=autocomplete_error,
        ui_components=totals_by_key.get(MetricName.UI_COMPONENT_INVOKED, 0),
        ui_modals=totals_by_key.get(MetricName.UI_MODAL_SUBMITTED, 0),
        ui_restricted=totals_by_key.get(MetricName.UI_INTERACTION_RESTRICTED, 0),
        ui_caller_denied=totals_by_key.get(MetricName.UI_INTERACTION_CALLER_DENIED, 0),
        commands_rejected=commands_rejected,
        commands_restricted=commands_restricted,
        commands_unknown=commands_unknown,
        commands_error=commands_error,
        command_success_rate_pct=command_success_rate_pct,
        top_commands=top_commands,
        reaction_fame_joins=reaction_joins,
        reaction_fame_raises=reaction_raises,
        reaction_fame_drops=reaction_drops,
    )
    efficiency = EfficiencyMetrics(
        latency_buckets=latency_counts,
        latency_under_250ms_pct=latency_under_250ms_pct,
        server_config_cache_hit_pct=_pct(numerator=cfg_hits, denominator=cfg_total),
        server_config_cache_total=cfg_total,
        user_timeout_cache_hit_pct=_pct(numerator=to_hits, denominator=to_total),
        user_timeout_cache_total=to_total,
        avatar_cache_hit_pct=_pct(numerator=av_hits, denominator=av_total),
        avatar_cache_total=av_total,
        reaction_fast_path_dropped=reaction_fast_dropped,
        reaction_fast_path_passed=reaction_fast_passed,
        reaction_fast_path_drop_pct=(
            _pct(numerator=reaction_fast_dropped, denominator=reaction_fast_total) if include_system_metrics else None
        ),
        debouncer_edits_scheduled=deb_scheduled,
        debouncer_edits_coalesced=deb_coalesced,
        debouncer_edits_sent=deb_sent,
        debouncer_reduction_pct=_pct(numerator=deb_coalesced, denominator=deb_scheduled),
        db_retries_operations=totals_by_key.get(MetricName.DB_RETRY_OPERATIONS, 0),
        db_retries_attempted=totals_by_key.get(MetricName.DB_RETRY_ATTEMPTED, 0),
        db_retries_recovered=totals_by_key.get(MetricName.DB_RETRY_RECOVERED, 0),
        db_retries_exhausted=totals_by_key.get(MetricName.DB_RETRY_EXHAUSTED, 0),
        mention_idempotency_deduplicated=totals_by_key.get(MetricName.SAFETY_MENTION_IDEMPOTENCY_DEDUPLICATED, 0),
        fame_reaction_duplicates_blocked=totals_by_key.get(MetricName.SAFETY_FAME_REACTION_DUPLICATE_BLOCKED, 0),
    )
    lifecycle = LifecycleMetrics(
        party_created=totals_by_key.get(MetricName.PARTY_CREATED, 0),
        party_deleted=totals_by_key.get(MetricName.PARTY_DELETED, 0),
        party_member_joined=totals_by_key.get(MetricName.PARTY_MEMBER_JOINED, 0),
        party_member_joined_temporary=totals_by_key.get(MetricName.PARTY_MEMBER_JOINED_TEMPORARY, 0),
        party_member_joined_permanent=totals_by_key.get(MetricName.PARTY_MEMBER_JOINED_PERMANENT, 0),
        party_member_left=totals_by_key.get(MetricName.PARTY_MEMBER_LEFT, 0),
        party_member_added=totals_by_key.get(MetricName.PARTY_MEMBER_ADDED, 0),
        party_member_removed=totals_by_key.get(MetricName.PARTY_MEMBER_REMOVED, 0),
        party_member_moved=totals_by_key.get(MetricName.PARTY_MEMBER_MOVED, 0),
        party_temp_expired_swept=totals_by_key.get(MetricName.PARTY_TEMP_EXPIRED_SWEPT, 0),
        timeout_created=totals_by_key.get(MetricName.TIMEOUT_CREATED, 0),
        timeout_cancelled=totals_by_key.get(MetricName.TIMEOUT_CANCELLED, 0),
    )
    return activity, efficiency, lifecycle


def _summarize_snapshots(*, snapshots: Sequence[UsageDailySnapshot]) -> SnapshotSummary:
    if not snapshots:
        return SnapshotSummary(
            latest_snapshot_day=None,
            latest_guild_count=0,
            latest_member_reach=0,
            latest_active_parties=0,
            latest_active_party_members=0,
            latest_custom_config_guilds=0,
        )
    latest_day = max(row.day for row in snapshots)
    latest_rows = [row for row in snapshots if row.day == latest_day]
    return SnapshotSummary(
        latest_snapshot_day=latest_day,
        latest_guild_count=len(latest_rows),
        latest_member_reach=sum(row.member_count for row in latest_rows),
        latest_active_parties=sum(row.active_parties for row in latest_rows),
        latest_active_party_members=sum(row.active_party_members for row in latest_rows),
        latest_custom_config_guilds=sum(1 for row in latest_rows if row.has_custom_config),
    )


async def build_usage_report(
    *,
    start_day: date,
    end_day: date,
    user_type_filter: ReportUserTypeFilter = ReportUserTypeFilter.ALL,
    server_id: int | None = None,
    curr_time: datetime | None = None,
) -> UsageReport:
    """Queries usage rollups and domain tables and aggregates a `UsageReport`."""
    if start_day > end_day:
        raise ValueError("start_day must be on or before end_day")

    resolved_now = resolve_now(curr_time=curr_time)
    start_time = datetime.combine(start_day, time.min, tzinfo=UTC)
    end_time = datetime.combine(end_day + timedelta(days=1), time.min, tzinfo=UTC)
    actor_lookback_start = min(start_day - timedelta(days=7), end_day - timedelta(days=29))

    counter_user_type: MetricUserType | None = None
    exclude_counter_user_type: MetricUserType | None = None
    actor_user_type: MetricActorType | None = None
    if user_type_filter is ReportUserTypeFilter.REGULAR:
        counter_user_type = MetricUserType.REGULAR
        actor_user_type = MetricActorType.REGULAR
    elif user_type_filter is ReportUserTypeFilter.ADMIN:
        counter_user_type = MetricUserType.ADMIN
        actor_user_type = MetricActorType.ADMIN
    elif user_type_filter is ReportUserTypeFilter.NON_SYSTEM:
        exclude_counter_user_type = MetricUserType.SYSTEM

    totals_by_key = await get_usage_counter_totals(
        start_day=start_day,
        end_day=end_day,
        server_id=server_id,
        user_type=counter_user_type,
        exclude_user_type=exclude_counter_user_type,
    )
    actor_days = await get_usage_actor_days(
        start_day=actor_lookback_start,
        end_day=end_day,
        server_id=server_id,
        user_type=actor_user_type,
    )
    snapshots = await get_usage_snapshots(
        start_day=start_day,
        end_day=end_day,
        server_id=server_id,
    )
    domain_totals = await get_domain_usage_totals(
        start_time=start_time,
        end_time=end_time,
        curr_time=resolved_now,
        server_id=server_id,
    )

    engagement = _compute_actor_metrics(actors=actor_days, start_day=start_day, end_day=end_day)
    activity, efficiency, lifecycle = _aggregate_counter_metrics(
        totals_by_key=totals_by_key,
        include_system_metrics=(user_type_filter is ReportUserTypeFilter.ALL),
    )
    snapshot_summary = _summarize_snapshots(snapshots=snapshots)

    return UsageReport(
        start_day=start_day,
        end_day=end_day,
        user_type_filter=user_type_filter,
        server_id=server_id,
        engagement=engagement,
        activity=activity,
        efficiency=efficiency,
        lifecycle=lifecycle,
        snapshots=snapshot_summary,
        domain_totals=DomainTotalsSummary.from_domain_totals(domain_totals),
    )


def _fmt_pct(value: float | None) -> str:
    return "N/A" if value is None else f"{value:.1f}%"


def format_usage_report_text(*, report: UsageReport) -> str:
    """Formats a `UsageReport` into a readable plain-text summary."""
    eng = report.engagement
    act = report.activity
    eff = report.efficiency
    life = report.lifecycle
    snap = report.snapshots
    dom = report.domain_totals

    scope_label = f"server {report.server_id}" if report.server_id is not None else "all servers"
    top_cmd_text = (
        ", ".join(f"{entry.command}={entry.count}" for entry in act.top_commands) if act.top_commands else "none"
    )
    latency_text = ", ".join(f"{bucket}={eff.latency_buckets.get(bucket, 0)}" for bucket in LATENCY_BUCKET_ORDER)
    fame_source_text = (
        ", ".join(f"{src}={cnt}" for src, cnt in dom.fame_transactions_by_source.items())
        if dom.fame_transactions_by_source
        else "none"
    )
    party_cat_text = (
        ", ".join(f"{cat}={cnt}" for cat, cnt in dom.active_parties_by_category.items())
        if dom.active_parties_by_category
        else "none"
    )
    snapshot_day_label = snap.latest_snapshot_day.isoformat() if snap.latest_snapshot_day else "none"
    reaction_fast_total = eff.reaction_fast_path_dropped + eff.reaction_fast_path_passed

    lines = [
        f"Grouchibot Usage Report ({report.start_day.isoformat()} to {report.end_day.isoformat()})",
        f"Scope: {scope_label} | User Type Filter: {report.user_type_filter.value}",
        "",
        "Engagement & Retention:",
        (
            f"  Unique active users: {eng.unique_active_users} "
            f"(admin={eng.admin_active_users}, regular={eng.regular_active_users}, "
            f"unknown={eng.unknown_active_users})"
        ),
        (
            f"  Avg DAU: {eng.avg_dau:.2f} | Peak DAU: {eng.peak_dau} | "
            f"WAU: {eng.wau} | MAU: {eng.mau} | Stickiness (DAU/MAU): {_fmt_pct(eng.stickiness_pct)}"
        ),
        (f"  D7 Retention: {_fmt_pct(eng.d7_retention_pct)} | WoW Retention: {_fmt_pct(eng.wow_retention_pct)}"),
        "",
        "Commands, UI & Reactions:",
        (
            f"  Commands succeeded: {act.total_commands_ok} "
            f"(slash={act.slash_commands_ok}, mention={act.mention_commands_ok}) | "
            f"Success rate: {_fmt_pct(act.command_success_rate_pct)}"
        ),
        (
            f"  Errors: {act.commands_error} | Rejected: {act.commands_rejected} | "
            f"Restricted: {act.commands_restricted} | Unknown mention: {act.commands_unknown}"
        ),
        (
            f"  Autocomplete: ok={act.autocomplete_ok}, restricted={act.autocomplete_restricted}, "
            f"error={act.autocomplete_error}"
        ),
        (
            f"  UI interactions: components={act.ui_components}, modals={act.ui_modals}, "
            f"restricted={act.ui_restricted}, caller_denied={act.ui_caller_denied}"
        ),
        (
            f"  Reaction fame: join_ins={act.reaction_fame_joins}, "
            f"general_raises={act.reaction_fame_raises}, general_drops={act.reaction_fame_drops}"
        ),
        f"  Top commands: {top_cmd_text}",
        "",
        "Latency & Engineering Efficiency:",
        f"  Latency <250ms: {_fmt_pct(eff.latency_under_250ms_pct)} ({latency_text})",
        (
            f"  Cache hit rates: server_config={_fmt_pct(eff.server_config_cache_hit_pct)} "
            f"(n={eff.server_config_cache_total}), "
            f"user_timeout={_fmt_pct(eff.user_timeout_cache_hit_pct)} "
            f"(n={eff.user_timeout_cache_total}), "
            f"avatar={_fmt_pct(eff.avatar_cache_hit_pct)} "
            f"(n={eff.avatar_cache_total})"
        ),
        (
            f"  Reaction fast-path dropped: {eff.reaction_fast_path_dropped}/{reaction_fast_total} "
            f"({_fmt_pct(eff.reaction_fast_path_drop_pct)})"
        ),
        (
            f"  Debouncer edits: scheduled={eff.debouncer_edits_scheduled}, "
            f"coalesced={eff.debouncer_edits_coalesced}, sent={eff.debouncer_edits_sent}, "
            f"reduction={_fmt_pct(eff.debouncer_reduction_pct)}"
        ),
        (
            f"  Reliability & safety: db_retries={eff.db_retries_recovered}/{eff.db_retries_operations} ops "
            f"(attempts={eff.db_retries_attempted}, exhausted={eff.db_retries_exhausted}), "
            f"edit_dedup={eff.mention_idempotency_deduplicated}, "
            f"dup_reaction_blocked={eff.fame_reaction_duplicates_blocked}"
        ),
        "",
        "Domain Lifecycle & Reach:",
        (
            f"  Party lifecycle: created={life.party_created}, deleted={life.party_deleted}, "
            f"joined={life.party_member_joined} "
            f"(perm={life.party_member_joined_permanent}, temp={life.party_member_joined_temporary}), "
            f"left={life.party_member_left}, added={life.party_member_added}, "
            f"removed={life.party_member_removed}, moved={life.party_member_moved}, "
            f"temp_expired_swept={life.party_temp_expired_swept}"
        ),
        f"  Timeouts: created={life.timeout_created}, cancelled={life.timeout_cancelled}",
        (
            f"  Latest snapshot ({snapshot_day_label}): guilds={snap.latest_guild_count}, "
            f"member_reach={snap.latest_member_reach}, active_parties={snap.latest_active_parties}, "
            f"active_party_members={snap.latest_active_party_members}, "
            f"custom_config_guilds={snap.latest_custom_config_guilds}"
        ),
        (
            f"  Domain DB totals: fame_givers={dom.unique_fame_givers}, "
            f"fame_receivers={dom.unique_fame_receivers}, "
            f"fame_msgs={dom.fame_messages_created}, "
            f"avg_joins={dom.avg_fame_message_joins:.2f}"
        ),
        f"  Fame tx by source: {fame_source_text}",
        f"  Active parties by category: {party_cat_text}",
    ]
    return "\n".join(lines)


def usage_report_to_dict(*, report: UsageReport) -> dict[str, object]:
    """Serializes a `UsageReport` into a JSON-compatible dictionary."""
    return report.model_dump(mode="json")


def build_usage_report_embed(
    *,
    report: UsageReport,
    curr_time: datetime | None = None,
) -> discord.Embed:
    """Builds a `discord.Embed` summarizing `report` within Discord field/title limits."""
    eng = report.engagement
    act = report.activity
    eff = report.efficiency
    life = report.lifecycle
    snap = report.snapshots

    scope_label = f"Server {report.server_id}" if report.server_id is not None else "All Servers"
    title = f"Grouchibot Usage Digest ({report.start_day.isoformat()} to {report.end_day.isoformat()})"[:256]
    top_cmd_text = (
        ", ".join(f"`{entry.command}` ({entry.count})" for entry in act.top_commands[:5])
        if act.top_commands
        else "None"
    )
    reaction_fast_total = eff.reaction_fast_path_dropped + eff.reaction_fast_path_passed

    embed = discord.Embed(
        title=title,
        description=f"Scope: **{scope_label}** | User Type: `{report.user_type_filter.value}`",
        color=WEBHOOK_REPORT_COLOR,
        timestamp=resolve_now(curr_time=curr_time),
    )
    embed.add_field(
        name="Active Users & Retention",
        value=(
            f"Unique: **{eng.unique_active_users}** "
            f"(Admin: {eng.admin_active_users}, Regular: {eng.regular_active_users}, "
            f"Unknown: {eng.unknown_active_users})\n"
            f"DAU avg/peak: **{eng.avg_dau:.1f}** / **{eng.peak_dau}** | "
            f"WAU: **{eng.wau}** | MAU: **{eng.mau}**\n"
            f"Stickiness: **{_fmt_pct(eng.stickiness_pct)}** | "
            f"D7: **{_fmt_pct(eng.d7_retention_pct)}** | "
            f"WoW: **{_fmt_pct(eng.wow_retention_pct)}**"
        )[:1024],
        inline=False,
    )
    embed.add_field(
        name="Commands, UI & Reactions",
        value=(
            f"Commands: **{act.total_commands_ok}** "
            f"(Slash: {act.slash_commands_ok}, Mention: {act.mention_commands_ok}) | "
            f"Success: **{_fmt_pct(act.command_success_rate_pct)}** "
            f"(Rejected: {act.commands_rejected})\n"
            f"UI: {act.ui_components} clicks, {act.ui_modals} modals | "
            f"Autocomplete: {act.autocomplete_ok} ok\n"
            f"Reaction fame: {act.reaction_fame_joins} join-ins, "
            f"{act.reaction_fame_raises} raises, {act.reaction_fame_drops} drops\n"
            f"Top: {top_cmd_text}"
        )[:1024],
        inline=False,
    )
    embed.add_field(
        name="Engineering Efficiency",
        value=(
            f"Latency <250ms: **{_fmt_pct(eff.latency_under_250ms_pct)}**\n"
            f"Cache hits: Config **{_fmt_pct(eff.server_config_cache_hit_pct)}** | "
            f"Timeout **{_fmt_pct(eff.user_timeout_cache_hit_pct)}** | "
            f"Avatar **{_fmt_pct(eff.avatar_cache_hit_pct)}**\n"
            f"Reaction fast-path drop: **{_fmt_pct(eff.reaction_fast_path_drop_pct)}** "
            f"({eff.reaction_fast_path_dropped}/{reaction_fast_total})\n"
            f"Debouncer reduction: **{_fmt_pct(eff.debouncer_reduction_pct)}** "
            f"({eff.debouncer_edits_coalesced}/{eff.debouncer_edits_scheduled})\n"
            f"Safety: {eff.db_retries_recovered}/{eff.db_retries_operations} DB retry ops "
            f"(attempts={eff.db_retries_attempted}, exhausted={eff.db_retries_exhausted}), "
            f"{eff.mention_idempotency_deduplicated} edit dedups, "
            f"{eff.fame_reaction_duplicates_blocked} dup reactions blocked"
        )[:1024],
        inline=False,
    )
    embed.add_field(
        name="Reach & Domain Lifecycle",
        value=(
            f"Guilds: **{snap.latest_guild_count}** (Custom config: {snap.latest_custom_config_guilds}) | "
            f"Member reach: **{snap.latest_member_reach}**\n"
            f"Parties: created={life.party_created}, joined={life.party_member_joined} "
            f"(perm={life.party_member_joined_permanent}, temp={life.party_member_joined_temporary}), "
            f"moved={life.party_member_moved}, expired_swept={life.party_temp_expired_swept}"
        )[:1024],
        inline=False,
    )
    return embed


def build_usage_report_webhook_payload(
    *,
    report: UsageReport,
    curr_time: datetime | None = None,
) -> dict[str, object]:
    """Builds a Discord webhook JSON payload summarizing `report` within embed limits."""
    embed = build_usage_report_embed(report=report, curr_time=curr_time)
    return {
        "username": WEBHOOK_REPORT_USERNAME,
        "allowed_mentions": {"parse": []},
        "embeds": [embed.to_dict()],
    }
