import asyncio
import logging
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta

import discord

from data.availability import mutations as data_mutations
from data.availability.queries import get_user_availability
from data.availability.types import ReplaceAvailabilityOverridesResult, ReplaceWeeklyAvailabilityResult
from data.common.errors import (
    UserAvailabilityOverrideCapacityError,
    UserAvailabilityOverrideSpanError,
    UserTimezoneRequiredError,
)
from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
from data.user_characters.queries import get_first_user_characters
from data.user_settings.queries import get_user_settings
from services.availability.errors import (
    AvailabilityError,
    AvailabilityParseIssue,
    AvailabilityParseIssueCode,
)
from services.availability.find_parser import parse_availability_find_time
from services.availability.intervals import total_weekly_minutes
from services.availability.parser import parse_availability_schedule
from services.availability.projection import (
    filter_active_overrides,
    project_effective_display_days,
    project_further_special_display_days,
    resolve_available_users_at_utc,
)
from services.availability.special_parser import parse_special_availability_schedule
from services.availability.types import (
    AVAILABILITY_FIND_LOOKAHEAD_DAYS,
    AVAILABILITY_OVERRIDE_SWEEP_GRACE_DAYS,
    DEFAULT_AVAILABILITY_LOCKS,
    DEFAULT_EFFECTIVE_VIEW_DAYS,
    AvailabilityClearScope,
    AvailabilityOverride,
    AvailableMemberEntry,
    ClearUserAvailabilityResult,
    DeleteExpiredAvailabilityOverridesResult,
    EffectiveAvailabilityView,
    FindAvailableUsersResult,
    LocalAvailabilityWindow,
    PreparedSpecialAvailability,
    PreparedWeeklyAvailability,
    SaveAvailabilityResult,
    UserAvailabilityState,
    WeeklyAvailabilityWindow,
    require_positive_int,
)
from services.classicrank.actions import lookup_classicrank_characters
from services.classicrank.errors import ClassicRankError, ClassicRankErrorCode
from services.classicrank.types import ClassicRankBatchLookupResult
from services.common import resolve_action_now, resolve_now
from services.context import GuildContext, UserTarget, resolve_user_target_id
from services.metrics import record_user_scoped_metric
from utils.lock import KeyedAsyncLock
from utils.metrics import increment_metric
from utils.timezone import TimezoneInfo, get_timezone_info
from utils.user import is_bot_or_system_user, resolve_guild_member_display_names

logger = logging.getLogger(__name__)


def _weekly_to_local_windows(*, windows: Sequence[WeeklyAvailabilityWindow]) -> tuple[LocalAvailabilityWindow, ...]:
    return tuple(
        LocalAvailabilityWindow(
            day_of_week=window.day_of_week,
            start_minute=window.start_minute,
            end_minute=window.end_minute,
        )
        for window in windows
    )


def _local_to_weekly_windows(*, windows: Sequence[LocalAvailabilityWindow]) -> tuple[WeeklyAvailabilityWindow, ...]:
    return tuple(
        WeeklyAvailabilityWindow(
            day_of_week=window.day_of_week,
            start_minute=window.start_minute,
            end_minute=window.end_minute,
        )
        for window in windows
    )


async def _require_user_timezone_info(
    *,
    user_id: int,
    curr_time: datetime,
    action: str | None = None,
) -> TimezoneInfo:
    settings = await get_user_settings(user_id=user_id, use_cache=False)
    if settings.timezone is None:
        raise AvailabilityError.timezone_required(user_id=user_id, action=action)
    return get_timezone_info(iana=settings.timezone, now=curr_time)


def parse_clear_scope(*, raw_scope: AvailabilityClearScope | str) -> AvailabilityClearScope:
    """Validates and normalizes a `/availability clear` scope string or enum."""
    if isinstance(raw_scope, AvailabilityClearScope):
        return raw_scope
    if not isinstance(raw_scope, str):
        raise AvailabilityError.invalid_clear_scope(raw_scope=str(raw_scope))
    normalized = raw_scope.strip().lower()
    try:
        return AvailabilityClearScope(normalized)
    except ValueError as err:
        raise AvailabilityError.invalid_clear_scope(raw_scope=raw_scope) from err


@contextmanager
def _translate_availability_mutation_errors(*, user_id: int) -> Iterator[None]:
    try:
        yield
    except UserTimezoneRequiredError as err:
        raise AvailabilityError.timezone_required(user_id=user_id) from err
    except UserAvailabilityOverrideCapacityError as err:
        raise AvailabilityError.override_capacity_reached(
            max_overrides=err.max_overrides,
            current_count=err.current_count,
            requested_count=err.requested_count,
        ) from err
    except UserAvailabilityOverrideSpanError as err:
        raise AvailabilityError.invalid_schedule(
            issues=(
                AvailabilityParseIssue(
                    line_number=1,
                    raw_line="",
                    code=AvailabilityParseIssueCode.OVERRIDE_SPAN_EXCEEDS_24H,
                    token=None,
                    resolved_date=err.override_date,
                ),
            )
        ) from err


def _build_save_availability_result(
    *,
    result: ReplaceWeeklyAvailabilityResult | ReplaceAvailabilityOverridesResult,
    tz_info: TimezoneInfo,
) -> SaveAvailabilityResult:
    saved_local = _weekly_to_local_windows(windows=result.availability.weekly_windows)
    active_overrides = filter_active_overrides(
        overrides=result.availability.overrides,
        local_now=tz_info.local_time,
    )
    return SaveAvailabilityResult(
        availability=result.availability,
        timezone_info=tz_info,
        weekly_windows=saved_local,
        active_overrides=active_overrides,
        total_weekly_minutes=total_weekly_minutes(windows=saved_local),
        changed=result.changed,
        profile_deleted=result.profile_deleted,
    )


async def load_user_availability(
    *,
    user: UserTarget,
    now: datetime | None = None,
    use_cache: bool = True,
) -> UserAvailabilityState:
    """Loads a user's canonical weekly schedule, active special overrides, and timezone metadata."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_now(now=now)
    settings, snapshot = await asyncio.gather(
        get_user_settings(user_id=user_id, use_cache=use_cache),
        get_user_availability(user_id=user_id, use_cache=use_cache),
    )
    tz_info = get_timezone_info(iana=settings.timezone, now=curr_time) if settings.timezone is not None else None
    weekly_local = _weekly_to_local_windows(windows=snapshot.weekly_windows)
    active_overrides = (
        filter_active_overrides(overrides=snapshot.overrides, local_now=tz_info.local_time)
        if tz_info is not None
        else ()
    )
    return UserAvailabilityState(
        user_id=user_id,
        timezone_info=tz_info,
        snapshot=snapshot,
        weekly_windows=weekly_local,
        active_overrides=active_overrides,
        total_weekly_minutes=total_weekly_minutes(windows=weekly_local),
    )


async def load_availability_view(
    *,
    target_user: UserTarget,
    viewer_user: UserTarget | None = None,
    force_utc: bool = False,
    days: int = DEFAULT_EFFECTIVE_VIEW_DAYS,
    now: datetime | None = None,
    use_cache: bool = True,
) -> EffectiveAvailabilityView:
    """Projects a target user's effective availability into the viewer's timezone or UTC."""
    days_count = require_positive_int(value=days, name="days")
    target_id = resolve_user_target_id(target=target_user)
    if is_bot_or_system_user(target_user):
        raise AvailabilityError.bot_target(user=target_user, action="view")

    viewer_id = resolve_user_target_id(target=viewer_user) if viewer_user is not None else None
    is_self = viewer_id is not None and viewer_id == target_id
    curr_time = resolve_now(now=now)

    if not force_utc and viewer_id is not None and not is_self:
        target_settings, target_snapshot, viewer_settings = await asyncio.gather(
            get_user_settings(user_id=target_id, use_cache=use_cache),
            get_user_availability(user_id=target_id, use_cache=use_cache),
            get_user_settings(user_id=viewer_id, use_cache=use_cache),
        )
    else:
        target_settings, target_snapshot = await asyncio.gather(
            get_user_settings(user_id=target_id, use_cache=use_cache),
            get_user_availability(user_id=target_id, use_cache=use_cache),
        )
        viewer_settings = target_settings if (is_self and not force_utc) else None

    target_tz_info = (
        get_timezone_info(iana=target_settings.timezone, now=curr_time)
        if target_settings.timezone is not None
        else None
    )

    if force_utc or viewer_settings is None or viewer_settings.timezone is None:
        display_tz_info = get_timezone_info(iana="UTC", now=curr_time)
        viewer_has_timezone = False
    else:
        display_tz_info = get_timezone_info(iana=viewer_settings.timezone, now=curr_time)
        viewer_has_timezone = True

    active_overrides = (
        filter_active_overrides(overrides=target_snapshot.overrides, local_now=target_tz_info.local_time)
        if target_tz_info is not None
        else ()
    )
    target_has_availability = bool(target_snapshot.weekly_windows or active_overrides)

    if target_tz_info is None or not target_has_availability:
        return EffectiveAvailabilityView(
            target_user_id=target_id,
            is_self=is_self,
            target_has_timezone=target_tz_info is not None,
            target_has_availability=False,
            updated_at=None,
            display_timezone=display_tz_info,
            viewer_has_timezone=viewer_has_timezone,
            effective_days=(),
            further_special_days=(),
            forced_utc=force_utc,
        )

    display_start_date = display_tz_info.local_time.date()
    effective_days = project_effective_display_days(
        weekly_windows=target_snapshot.weekly_windows,
        active_overrides=active_overrides,
        owner_tz=target_tz_info.iana,
        display_tz=display_tz_info.iana,
        start_date=display_start_date,
        num_days=days_count,
    )
    further_special_days = project_further_special_display_days(
        weekly_windows=target_snapshot.weekly_windows,
        active_overrides=active_overrides,
        owner_tz=target_tz_info.iana,
        display_tz=display_tz_info.iana,
        after_display_date=display_start_date + timedelta(days=days_count - 1),
    )

    return EffectiveAvailabilityView(
        target_user_id=target_id,
        is_self=is_self,
        target_has_timezone=True,
        target_has_availability=True,
        updated_at=target_snapshot.updated_at,
        display_timezone=display_tz_info,
        viewer_has_timezone=viewer_has_timezone,
        effective_days=effective_days,
        further_special_days=further_special_days,
        forced_utc=force_utc,
    )


async def _commit_weekly_windows(
    *,
    user: UserTarget,
    user_id: int,
    local_windows: Sequence[LocalAvailabilityWindow],
    ctx: GuildContext | None,
    curr_time: datetime,
    locks: KeyedAsyncLock[int],
) -> SaveAvailabilityResult:
    weekly_windows = _local_to_weekly_windows(windows=local_windows)
    async with locks.acquire(user_id):
        tz_info = await _require_user_timezone_info(user_id=user_id, curr_time=curr_time)
        with _translate_availability_mutation_errors(user_id=user_id):
            result = await data_mutations.replace_weekly_availability(
                user_id=user_id,
                windows=weekly_windows,
                curr_time=curr_time,
            )

    if result.changed:
        record_user_scoped_metric(
            metric_key=MetricName.USER_AVAILABILITY_WEEKLY_UPDATED,
            user=user,
            ctx=ctx,
        )

    return _build_save_availability_result(result=result, tz_info=tz_info)


async def _commit_special_overrides(
    *,
    user: UserTarget,
    user_id: int,
    overrides: Sequence[AvailabilityOverride],
    ctx: GuildContext | None,
    curr_time: datetime,
    locks: KeyedAsyncLock[int],
) -> SaveAvailabilityResult:
    async with locks.acquire(user_id):
        tz_info = await _require_user_timezone_info(user_id=user_id, curr_time=curr_time)
        with _translate_availability_mutation_errors(user_id=user_id):
            result = await data_mutations.replace_availability_overrides(
                user_id=user_id,
                overrides=overrides,
                curr_time=curr_time,
            )

    if result.changed:
        record_user_scoped_metric(
            metric_key=MetricName.USER_AVAILABILITY_SPECIAL_UPDATED,
            user=user,
            ctx=ctx,
        )

    return _build_save_availability_result(result=result, tz_info=tz_info)


async def prepare_replace_weekly_availability(
    *,
    user: UserTarget,
    raw_text: str,
    ctx: GuildContext | None = None,
    now: datetime | None = None,
) -> PreparedWeeklyAvailability:
    """Validates and parses recurring weekly availability without persisting changes."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_action_now(now=now, ctx=ctx)
    tz_info = await _require_user_timezone_info(user_id=user_id, curr_time=curr_time)
    local_windows = parse_availability_schedule(raw_text=raw_text)
    return PreparedWeeklyAvailability(
        timezone_info=tz_info,
        weekly_windows=local_windows,
        total_weekly_minutes=total_weekly_minutes(windows=local_windows),
    )


async def prepare_replace_special_availability(
    *,
    user: UserTarget,
    raw_text: str,
    ctx: GuildContext | None = None,
    now: datetime | None = None,
) -> PreparedSpecialAvailability:
    """Validates and parses replacement special-date overrides without persisting changes."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_action_now(now=now, ctx=ctx)
    tz_info = await _require_user_timezone_info(user_id=user_id, curr_time=curr_time)
    parsed_overrides = parse_special_availability_schedule(
        raw_text=raw_text,
        local_now=tz_info.local_time,
        allow_empty=True,
    )
    return PreparedSpecialAvailability(
        timezone_info=tz_info,
        overrides=parsed_overrides,
    )


async def save_prepared_weekly_availability(
    *,
    user: UserTarget,
    prepared: PreparedWeeklyAvailability,
    ctx: GuildContext | None = None,
    now: datetime | None = None,
    locks: KeyedAsyncLock[int] = DEFAULT_AVAILABILITY_LOCKS,
) -> SaveAvailabilityResult:
    """Atomically replaces a user's recurring weekly availability from a previously prepared edit."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_action_now(now=now, ctx=ctx)
    return await _commit_weekly_windows(
        user=user,
        user_id=user_id,
        local_windows=prepared.weekly_windows,
        ctx=ctx,
        curr_time=curr_time,
        locks=locks,
    )


async def save_prepared_special_availability(
    *,
    user: UserTarget,
    prepared: PreparedSpecialAvailability,
    ctx: GuildContext | None = None,
    now: datetime | None = None,
    locks: KeyedAsyncLock[int] = DEFAULT_AVAILABILITY_LOCKS,
) -> SaveAvailabilityResult:
    """Atomically replaces all special-date overrides for a user from a previously prepared edit."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_action_now(now=now, ctx=ctx)
    return await _commit_special_overrides(
        user=user,
        user_id=user_id,
        overrides=prepared.overrides,
        ctx=ctx,
        curr_time=curr_time,
        locks=locks,
    )


async def clear_user_availability(
    *,
    user: UserTarget,
    scope: AvailabilityClearScope | str = AvailabilityClearScope.ALL,
    ctx: GuildContext | None = None,
    now: datetime | None = None,
    locks: KeyedAsyncLock[int] = DEFAULT_AVAILABILITY_LOCKS,
) -> ClearUserAvailabilityResult:
    """Clears weekly, special, or all saved availability for a user."""
    resolved_scope = parse_clear_scope(raw_scope=scope)
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_action_now(now=now, ctx=ctx)

    async with locks.acquire(user_id):
        result = await data_mutations.clear_user_availability(
            user_id=user_id,
            curr_time=curr_time,
            scope=resolved_scope,
        )

    if result.cleared_anything:
        record_user_scoped_metric(
            metric_key=MetricName.USER_AVAILABILITY_CLEARED,
            user=user,
            ctx=ctx,
        )

    return result


async def sweep_expired_special_availability(
    *,
    now: datetime | None = None,
) -> DeleteExpiredAvailabilityOverridesResult:
    """Sweeps expired special-date overrides older than the global grace window."""
    curr_time = resolve_now(now=now)
    cutoff_date = curr_time.date() - timedelta(days=AVAILABILITY_OVERRIDE_SWEEP_GRACE_DAYS)
    result = await data_mutations.delete_expired_availability_overrides(cutoff_date=cutoff_date)
    if result.overrides_deleted > 0:
        increment_metric(
            server_id=GLOBAL_METRIC_SERVER_ID,
            metric_key=MetricName.USER_AVAILABILITY_OVERRIDES_EXPIRED_SWEPT,
            user_type=MetricUserType.SYSTEM,
            delta=result.overrides_deleted,
        )
    return result


def _find_entry_sort_key(entry: AvailableMemberEntry) -> tuple[int, int, int, float, str, int]:
    if entry.classicrank_character is not None:
        tier = 0
        neg_level = -entry.classicrank_character.level
    elif entry.character_name is not None:
        tier = 1
        neg_level = 0
    else:
        tier = 2
        neg_level = 0
    beyond_rank = 0 if entry.extends_beyond_lookahead else 1
    return (
        tier,
        neg_level,
        beyond_rank,
        -entry.remaining.total_seconds(),
        entry.display_name.casefold(),
        entry.user_id,
    )


async def find_available_users(
    *,
    requester: UserTarget,
    ctx: GuildContext,
    raw_when: str | None = None,
    now: datetime | None = None,
    lookahead_days: int = AVAILABILITY_FIND_LOOKAHEAD_DAYS,
) -> FindAvailableUsersResult:
    """Finds current server members available at `<when>` (defaulting to now), sorted by character level."""
    requester_id = resolve_user_target_id(target=requester)
    lookahead = require_positive_int(value=lookahead_days, name="lookahead_days")
    curr_time = resolve_action_now(now=now, ctx=ctx)

    guild = ctx.guild if ctx.guild is not None else (ctx.bot.get_guild(ctx.guild_id) if ctx.bot is not None else None)
    if guild is None:
        raise AvailabilityError.guild_only()

    requester_tz = await _require_user_timezone_info(
        user_id=requester_id,
        curr_time=curr_time,
        action="find",
    )
    parsed_when = parse_availability_find_time(
        raw_when=raw_when,
        now_utc=curr_time,
        timezone=requester_tz.iana,
    )

    available_windows = await resolve_available_users_at_utc(
        target_utc=parsed_when.target_utc,
        lookahead_days=lookahead,
    )
    if not available_windows:
        return FindAvailableUsersResult(
            guild_id=ctx.guild_id,
            target_utc=parsed_when.target_utc,
            is_now=parsed_when.is_now,
            lookahead_days=lookahead,
            entries=(),
        )

    known_members: dict[int, discord.Member] = {}
    if isinstance(requester, discord.Member):
        requester_guild = getattr(requester, "guild", None)
        requester_guild_id = getattr(requester_guild, "id", None)
        if requester_guild is None or requester_guild_id == ctx.guild_id:
            known_members[requester_id] = requester

    member_names = await resolve_guild_member_display_names(
        guild=guild,
        user_ids=[w.user_id for w in available_windows],
        known_members=known_members or None,
    )
    server_windows = [w for w in available_windows if w.user_id in member_names]
    if not server_windows:
        return FindAvailableUsersResult(
            guild_id=ctx.guild_id,
            target_utc=parsed_when.target_utc,
            is_now=parsed_when.is_now,
            lookahead_days=lookahead,
            entries=(),
        )

    first_chars = await get_first_user_characters(user_ids=[w.user_id for w in server_windows])
    classicrank_lookup: ClassicRankBatchLookupResult | None = None
    if first_chars:
        try:
            classicrank_lookup = await lookup_classicrank_characters(
                names=[char.name for char in first_chars.values()],
                now=curr_time,
            )
        except ClassicRankError as err:
            if err.code is not ClassicRankErrorCode.AUTH_FAILED:
                logger.warning(
                    "ClassicRank batch lookup failed (%s) during availability find in server %s",
                    err.code.value,
                    ctx.guild_id,
                )
        except Exception:
            logger.warning(
                "Unexpected error during ClassicRank batch lookup in availability find for server %s",
                ctx.guild_id,
                exc_info=True,
            )

    entries: list[AvailableMemberEntry] = []
    for window in server_windows:
        char = first_chars.get(window.user_id)
        cr_result = (
            classicrank_lookup.get(name=char.name) if (char is not None and classicrank_lookup is not None) else None
        )
        classicrank_char = cr_result.character if cr_result is not None else None
        entries.append(
            AvailableMemberEntry(
                user_id=window.user_id,
                display_name=member_names[window.user_id],
                available_until_utc=window.available_until_utc,
                remaining=window.remaining,
                extends_beyond_lookahead=window.extends_beyond_lookahead,
                character_name=char.name if char is not None else None,
                classicrank_character=classicrank_char,
            )
        )

    entries.sort(key=_find_entry_sort_key)
    return FindAvailableUsersResult(
        guild_id=ctx.guild_id,
        target_utc=parsed_when.target_utc,
        is_now=parsed_when.is_now,
        lookahead_days=lookahead,
        entries=tuple(entries),
    )
