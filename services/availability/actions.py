import asyncio
import logging
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta

import discord

from data.availability import mutations as data_mutations
from data.availability.queries import get_user_availability
from data.availability.types import (
    ReplaceAvailabilityOverridesResult,
    ReplaceWeeklyAvailabilityResult,
    UserAvailabilitySnapshot,
)
from data.common.errors import (
    UserAvailabilityOverrideCapacityError,
    UserAvailabilityOverrideSpanError,
    UserTimezoneRequiredError,
)
from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
from data.user_settings.queries import get_user_settings
from services.availability.errors import (
    AvailabilityError,
    AvailabilityParseIssue,
    AvailabilityParseIssueCode,
)
from services.availability.intervals import total_weekly_minutes
from services.availability.parser import parse_availability_schedule
from services.availability.projection import (
    filter_active_overrides,
    project_effective_display_days,
    project_further_special_display_days,
)
from services.availability.special_parser import parse_special_availability_schedule
from services.availability.types import (
    AVAILABILITY_OVERRIDE_SWEEP_GRACE_DAYS,
    DEFAULT_AVAILABILITY_LOCKS,
    DEFAULT_EFFECTIVE_VIEW_DAYS,
    AvailabilityClearScope,
    AvailabilityOverride,
    AvailabilityPauseOutcome,
    ClearUserAvailabilityResult,
    DeleteExpiredAvailabilityOverridesResult,
    EffectiveAvailabilityView,
    LocalAvailabilityWindow,
    PreparedSpecialAvailability,
    PreparedWeeklyAvailability,
    SaveAvailabilityResult,
    UpdateAvailabilityPauseResult,
    UserAvailabilityState,
    WeeklyAvailabilityWindow,
    require_positive_int,
)
from services.common import authorize_server_admin, resolve_action_now, resolve_now
from services.context import GuildContext, UserTarget, resolve_user_target_id
from services.metrics import record_user_scoped_metric
from services.rotation_hooks import notify_rotation_user_updated
from utils.lock import KeyedAsyncLock
from utils.metrics import increment_metric
from utils.timezone import TimezoneInfo, get_timezone_info
from utils.user import is_bot_or_system_user, is_guild_chunked
from utils.validation import is_strict_int

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _ResolvedAvailabilityActionTarget:
    """Resolved owner, metric attribution actor, and optional admin ID for availability moderation."""

    owner_user_id: int
    metric_actor: UserTarget
    admin_actor_id: int | None = None


def _reject_bot_target(*, user: UserTarget, action: str) -> None:
    if not isinstance(user, int) and is_bot_or_system_user(user):
        raise AvailabilityError.bot_target(user=user, action=action)


def _ensure_guild_member_target(*, target: UserTarget, guild_id: int, action: str) -> discord.Member:
    target_id = resolve_user_target_id(target=target)
    if not isinstance(target, discord.Member):
        raise AvailabilityError.member_not_found(user_id=target_id, action=action)
    target_guild_id = getattr(getattr(target, "guild", None), "id", None)
    if is_strict_int(target_guild_id) and target_guild_id != guild_id:
        raise AvailabilityError.member_not_found(user_id=target_id, action=action)
    return target


async def _fetch_current_guild_member(
    *,
    guild: discord.Guild | None,
    user_id: int,
    action: str,
) -> discord.Member:
    """Resolves a guild member from cache when chunked, otherwise fetches over REST."""
    if guild is None:
        raise AvailabilityError.member_not_found(user_id=user_id, action=action)
    if is_guild_chunked(guild=guild):
        cached = guild.get_member(user_id)
        if cached is None:
            raise AvailabilityError.member_not_found(user_id=user_id, action=action)
        return cached
    try:
        return await guild.fetch_member(user_id)
    except discord.NotFound as err:
        raise AvailabilityError.member_not_found(user_id=user_id, action=action) from err


async def _resolve_pause_action_target(
    *,
    user: UserTarget,
    actor: discord.User | discord.Member | None,
    ctx: GuildContext | None,
    action: str,
    verify_current_member: bool = False,
) -> _ResolvedAvailabilityActionTarget:
    user_id = resolve_user_target_id(target=user)
    actor_id = resolve_user_target_id(target=actor) if actor is not None else None
    if actor is None or actor_id == user_id:
        _reject_bot_target(user=user, action=action)
        return _ResolvedAvailabilityActionTarget(
            owner_user_id=user_id,
            metric_actor=actor if actor is not None else user,
            admin_actor_id=None,
        )

    if ctx is None:
        raise AvailabilityError.guild_only()

    admin_action = f"admin_{action}"
    await authorize_server_admin(guild_id=ctx.guild_id, user=actor)
    if verify_current_member:
        resolved_owner = await _fetch_current_guild_member(
            guild=ctx.guild,
            user_id=user_id,
            action=admin_action,
        )
    else:
        resolved_owner = _ensure_guild_member_target(
            target=user,
            guild_id=ctx.guild_id,
            action=admin_action,
        )
    _reject_bot_target(user=resolved_owner, action=admin_action)
    return _ResolvedAvailabilityActionTarget(
        owner_user_id=user_id,
        metric_actor=actor,
        admin_actor_id=actor_id,
    )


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


async def _require_user_timezone_info(*, user_id: int, curr_time: datetime) -> TimezoneInfo:
    settings = await get_user_settings(user_id=user_id, use_cache=False)
    if settings.timezone is None:
        raise AvailabilityError.timezone_required(user_id=user_id)
    return get_timezone_info(iana=settings.timezone, curr_time=curr_time)


def parse_clear_scope(*, raw_scope: AvailabilityClearScope | str) -> AvailabilityClearScope:
    """Validates and normalizes an availability clear scope string or enum."""
    if isinstance(raw_scope, AvailabilityClearScope):
        return raw_scope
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


def _build_user_availability_state(
    *,
    user_id: int,
    tz_info: TimezoneInfo | None,
    snapshot: UserAvailabilitySnapshot,
    active_overrides: tuple[AvailabilityOverride, ...] | None = None,
) -> UserAvailabilityState:
    weekly_local = _weekly_to_local_windows(windows=snapshot.weekly_windows)
    resolved_overrides = (
        active_overrides
        if active_overrides is not None
        else (
            filter_active_overrides(overrides=snapshot.overrides, local_now=tz_info.local_time)
            if tz_info is not None
            else ()
        )
    )
    return UserAvailabilityState(
        user_id=user_id,
        timezone_info=tz_info,
        snapshot=snapshot,
        weekly_windows=weekly_local,
        active_overrides=resolved_overrides,
        total_weekly_minutes=total_weekly_minutes(windows=weekly_local),
    )


async def load_user_availability(
    *,
    user: UserTarget,
    curr_time: datetime | None = None,
    use_cache: bool = True,
) -> UserAvailabilityState:
    """Loads a user's canonical weekly schedule, active special overrides, and timezone metadata."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_now(curr_time=curr_time)
    settings, snapshot = await asyncio.gather(
        get_user_settings(user_id=user_id, use_cache=use_cache),
        get_user_availability(user_id=user_id, use_cache=use_cache),
    )
    tz_info = get_timezone_info(iana=settings.timezone, curr_time=curr_time) if settings.timezone is not None else None
    return _build_user_availability_state(
        user_id=user_id,
        tz_info=tz_info,
        snapshot=snapshot,
    )


async def load_availability_view(
    *,
    target_user: UserTarget,
    viewer_user: UserTarget | None = None,
    force_utc: bool = False,
    days: int = DEFAULT_EFFECTIVE_VIEW_DAYS,
    curr_time: datetime | None = None,
    use_cache: bool = True,
) -> EffectiveAvailabilityView:
    """Projects a target user's effective availability into the viewer's timezone or UTC."""
    days_count = require_positive_int(value=days, name="days")
    target_id = resolve_user_target_id(target=target_user)
    if is_bot_or_system_user(target_user):
        raise AvailabilityError.bot_target(user=target_user, action="view")

    viewer_id = resolve_user_target_id(target=viewer_user) if viewer_user is not None else None
    is_self = viewer_id is not None and viewer_id == target_id
    curr_time = resolve_now(curr_time=curr_time)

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
        get_timezone_info(iana=target_settings.timezone, curr_time=curr_time)
        if target_settings.timezone is not None
        else None
    )

    if force_utc or viewer_settings is None or viewer_settings.timezone is None:
        display_tz_info = get_timezone_info(iana="UTC", curr_time=curr_time)
        viewer_has_timezone = False
    else:
        display_tz_info = get_timezone_info(iana=viewer_settings.timezone, curr_time=curr_time)
        viewer_has_timezone = True

    active_overrides = (
        filter_active_overrides(overrides=target_snapshot.overrides, local_now=target_tz_info.local_time)
        if target_tz_info is not None
        else ()
    )
    target_has_availability = bool(target_snapshot.weekly_windows or active_overrides)
    # Only populate owner_state for self-views so target timezone metadata is never exposed to other viewers.
    owner_state = (
        _build_user_availability_state(
            user_id=target_id,
            tz_info=target_tz_info,
            snapshot=target_snapshot,
            active_overrides=active_overrides,
        )
        if is_self
        else None
    )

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
            target_is_paused=False,
            owner_state=owner_state,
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
        target_is_paused=target_snapshot.is_paused,
        owner_state=owner_state,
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
        notify_rotation_user_updated(user_id=user_id)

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
        notify_rotation_user_updated(user_id=user_id)

    return _build_save_availability_result(result=result, tz_info=tz_info)


async def prepare_replace_weekly_availability(
    *,
    user: UserTarget,
    raw_text: str,
    ctx: GuildContext | None = None,
    curr_time: datetime | None = None,
) -> PreparedWeeklyAvailability:
    """Validates and parses recurring weekly availability without persisting changes."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_action_now(curr_time=curr_time, ctx=ctx)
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
    curr_time: datetime | None = None,
) -> PreparedSpecialAvailability:
    """Validates and parses replacement special-date overrides without persisting changes."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_action_now(curr_time=curr_time, ctx=ctx)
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
    curr_time: datetime | None = None,
    locks: KeyedAsyncLock[int] = DEFAULT_AVAILABILITY_LOCKS,
) -> SaveAvailabilityResult:
    """Atomically replaces a user's recurring weekly availability from a previously prepared edit."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_action_now(curr_time=curr_time, ctx=ctx)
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
    curr_time: datetime | None = None,
    locks: KeyedAsyncLock[int] = DEFAULT_AVAILABILITY_LOCKS,
) -> SaveAvailabilityResult:
    """Atomically replaces all special-date overrides for a user from a previously prepared edit."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_action_now(curr_time=curr_time, ctx=ctx)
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
    curr_time: datetime | None = None,
    locks: KeyedAsyncLock[int] = DEFAULT_AVAILABILITY_LOCKS,
) -> ClearUserAvailabilityResult:
    """Clears weekly, special, or all saved availability for a user."""
    resolved_scope = parse_clear_scope(raw_scope=scope)
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_action_now(curr_time=curr_time, ctx=ctx)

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
        notify_rotation_user_updated(user_id=user_id)

    return result


async def sweep_expired_special_availability(
    *,
    curr_time: datetime | None = None,
) -> DeleteExpiredAvailabilityOverridesResult:
    """Sweeps expired special-date overrides older than the global grace window."""
    curr_time = resolve_now(curr_time=curr_time)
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


async def _update_availability_pause_state(
    *,
    user: UserTarget,
    is_paused: bool,
    ctx: GuildContext | None,
    curr_time: datetime | None,
    actor: discord.User | discord.Member | None,
    locks: KeyedAsyncLock[int],
    verify_target_member: bool = False,
) -> UpdateAvailabilityPauseResult:
    resolved = await _resolve_pause_action_target(
        user=user,
        actor=actor,
        ctx=ctx,
        action="pause" if is_paused else "unpause",
        verify_current_member=verify_target_member,
    )
    user_id = resolved.owner_user_id
    curr_time = resolve_action_now(curr_time=curr_time, ctx=ctx)

    async with locks.acquire(user_id):
        settings, snapshot = await asyncio.gather(
            get_user_settings(user_id=user_id, use_cache=False),
            get_user_availability(user_id=user_id, use_cache=False),
        )
        tz_info = (
            get_timezone_info(iana=settings.timezone, curr_time=curr_time) if settings.timezone is not None else None
        )
        active_overrides = (
            filter_active_overrides(overrides=snapshot.overrides, local_now=tz_info.local_time)
            if tz_info is not None
            else ()
        )
        has_active = tz_info is not None and bool(snapshot.weekly_windows or active_overrides)
        if not has_active:
            if snapshot.has_availability:
                await data_mutations.clear_user_availability(
                    user_id=user_id,
                    curr_time=curr_time,
                    scope=AvailabilityClearScope.ALL,
                )
            return UpdateAvailabilityPauseResult(
                user_id=user_id,
                availability=UserAvailabilitySnapshot(user_id=user_id),
                outcome=AvailabilityPauseOutcome.NO_AVAILABILITY,
            )

        result = await data_mutations.set_user_availability_paused(
            user_id=user_id,
            is_paused=is_paused,
            curr_time=curr_time,
        )

    if not result.has_profile:
        return UpdateAvailabilityPauseResult(
            user_id=user_id,
            availability=result.availability,
            outcome=AvailabilityPauseOutcome.NO_AVAILABILITY,
        )

    if is_paused:
        outcome = AvailabilityPauseOutcome.PAUSED if result.changed else AvailabilityPauseOutcome.ALREADY_PAUSED
        metric_key = MetricName.USER_AVAILABILITY_PAUSED
    else:
        outcome = AvailabilityPauseOutcome.UNPAUSED if result.changed else AvailabilityPauseOutcome.NOT_PAUSED
        metric_key = MetricName.USER_AVAILABILITY_UNPAUSED

    if result.changed:
        record_user_scoped_metric(
            metric_key=metric_key,
            user=resolved.metric_actor,
            ctx=ctx,
        )
        if resolved.admin_actor_id is not None and ctx is not None:
            logger.info(
                "Admin %s %s availability for user %s in server %s",
                resolved.admin_actor_id,
                "paused" if is_paused else "unpaused",
                user_id,
                ctx.guild_id,
            )
        notify_rotation_user_updated(user_id=user_id)

    return UpdateAvailabilityPauseResult(
        user_id=user_id,
        availability=result.availability,
        outcome=outcome,
    )


async def pause_user_availability(
    *,
    user: UserTarget,
    ctx: GuildContext | None = None,
    curr_time: datetime | None = None,
    actor: discord.User | discord.Member | None = None,
    verify_target_member: bool = False,
    locks: KeyedAsyncLock[int] = DEFAULT_AVAILABILITY_LOCKS,
) -> UpdateAvailabilityPauseResult:
    """Pauses a user's saved availability schedule (with server admin authorization for other users)."""
    return await _update_availability_pause_state(
        user=user,
        is_paused=True,
        ctx=ctx,
        curr_time=curr_time,
        actor=actor,
        verify_target_member=verify_target_member,
        locks=locks,
    )


async def unpause_user_availability(
    *,
    user: UserTarget,
    ctx: GuildContext | None = None,
    curr_time: datetime | None = None,
    actor: discord.User | discord.Member | None = None,
    verify_target_member: bool = False,
    locks: KeyedAsyncLock[int] = DEFAULT_AVAILABILITY_LOCKS,
) -> UpdateAvailabilityPauseResult:
    """Resumes a user's paused availability schedule (with server admin authorization for other users)."""
    return await _update_availability_pause_state(
        user=user,
        is_paused=False,
        ctx=ctx,
        curr_time=curr_time,
        actor=actor,
        verify_target_member=verify_target_member,
        locks=locks,
    )
