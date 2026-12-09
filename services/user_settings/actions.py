from datetime import datetime

from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
from data.user_settings.mutations import update_user_settings
from data.user_settings.queries import get_user_settings
from services.common import resolve_now
from services.context import GuildContext, UserTarget, resolve_user_target_id
from services.metrics import resolve_metric_user_type
from services.user_settings.errors import UserSettingsError
from services.user_settings.types import UpdateTimezoneResult, UserSettingsSnapshot
from utils.metrics import increment_metric
from utils.timezone import (
    MAX_TIMEZONE_AUTOCOMPLETE_RESULTS,
    InvalidTimezoneError,
    TimezoneInfo,
    get_timezone_info,
    resolve_timezone,
    search_timezones,
)


def _record_user_settings_metric(
    *,
    metric_key: MetricName,
    user: UserTarget,
    ctx: GuildContext | None,
) -> None:
    if ctx is not None:
        increment_metric(
            server_id=ctx.guild_id,
            metric_key=metric_key,
            user_type=resolve_metric_user_type(guild_id=ctx.guild_id, user=user),
        )
        return
    increment_metric(
        server_id=GLOBAL_METRIC_SERVER_ID,
        metric_key=metric_key,
        user_type=MetricUserType.REGULAR,
    )


async def load_user_settings(
    *,
    user: UserTarget,
    use_cache: bool = True,
    now: datetime | None = None,
) -> UserSettingsSnapshot:
    """Loads a user's settings and resolves display metadata for configured values."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_now(now=now)
    settings = await get_user_settings(user_id=user_id, use_cache=use_cache)
    tz_info = get_timezone_info(iana=settings.timezone, now=curr_time) if settings.timezone is not None else None
    return UserSettingsSnapshot(settings=settings, timezone_info=tz_info)


async def set_user_timezone(
    *,
    user: UserTarget,
    raw_timezone: str | None,
    ctx: GuildContext | None = None,
    now: datetime | None = None,
) -> UpdateTimezoneResult:
    """Validates and persists a user's timezone from friendly input."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_now(now=now if now is not None else (ctx.now if ctx is not None else None))

    try:
        canonical_tz = resolve_timezone(raw_timezone=raw_timezone, now=curr_time)
    except InvalidTimezoneError as err:
        raise UserSettingsError.from_timezone_error(error=err) from err

    current = await get_user_settings(user_id=user_id, use_cache=False)
    previous_timezone = current.timezone
    saved = await update_user_settings(
        user_id=user_id,
        curr_time=curr_time,
        timezone=canonical_tz,
    )
    changed = saved.timezone != previous_timezone
    if changed:
        _record_user_settings_metric(
            metric_key=MetricName.USER_SETTINGS_TIMEZONE_UPDATED,
            user=user,
            ctx=ctx,
        )
    return UpdateTimezoneResult(
        settings=saved,
        previous_timezone=previous_timezone,
        timezone_info=get_timezone_info(iana=canonical_tz, now=curr_time),
        changed=changed,
    )


async def clear_user_timezone(
    *,
    user: UserTarget,
    ctx: GuildContext | None = None,
    now: datetime | None = None,
) -> UpdateTimezoneResult:
    """Clears a user's configured timezone if currently set."""
    user_id = resolve_user_target_id(target=user)
    curr_time = resolve_now(now=now if now is not None else (ctx.now if ctx is not None else None))

    current = await get_user_settings(user_id=user_id, use_cache=False)
    if current.timezone is None:
        return UpdateTimezoneResult(
            settings=current,
            previous_timezone=None,
            timezone_info=None,
            changed=False,
        )

    previous_timezone = current.timezone
    saved = await update_user_settings(
        user_id=user_id,
        curr_time=curr_time,
        timezone=None,
    )
    _record_user_settings_metric(
        metric_key=MetricName.USER_SETTINGS_TIMEZONE_CLEARED,
        user=user,
        ctx=ctx,
    )
    return UpdateTimezoneResult(
        settings=saved,
        previous_timezone=previous_timezone,
        timezone_info=None,
        changed=True,
    )


async def update_user_timezone_from_input(
    *,
    user: UserTarget,
    raw_timezone: str | None,
    ctx: GuildContext | None = None,
    now: datetime | None = None,
) -> UpdateTimezoneResult:
    """Sets or clears a user's timezone from modal or command input (blank clears)."""
    if raw_timezone is None or not raw_timezone.strip():
        return await clear_user_timezone(user=user, ctx=ctx, now=now)
    return await set_user_timezone(user=user, raw_timezone=raw_timezone, ctx=ctx, now=now)


def search_timezone_candidates(
    *,
    query: str = "",
    limit: int = MAX_TIMEZONE_AUTOCOMPLETE_RESULTS,
    now: datetime | None = None,
) -> list[TimezoneInfo]:
    """Searches canonical IANA timezones for slash command autocomplete."""
    return search_timezones(query=query, limit=limit, now=resolve_now(now=now))
