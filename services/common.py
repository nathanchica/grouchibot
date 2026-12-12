import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Final, Self

import discord

from data.common.validators import ensure_utc_datetime
from data.config.cache import peek_cached_server_config
from data.config.constants import DEFAULT_EMBED_COLOR
from data.config.models import ServerConfig
from data.config.queries import get_server_config
from data.timeout.cache import get_cached_server_timeouts, peek_cached_user_timeout
from data.timeout.models import UserTimeout
from data.timeout.queries import get_user_timeout
from services.context import GuildContext
from services.errors import (
    AdminPermissionError,
    RestrictionVerificationError,
    ServerConfigLookupError,
    TimeoutLookupError,
)
from utils.perms import has_member_role_data, is_role_blocked, is_server_admin

logger = logging.getLogger(__name__)

# Keep default lookups at 2s so undeferred Discord interactions fail fast inside the 3s response window;
# deferred interactions, background warmups, and non-interaction Gateway events pass the 10s cold-start timeout.
DEFAULT_SERVER_CONFIG_LOOKUP_SECONDS: Final[float] = 2.0
DEFAULT_TIMEOUT_LOOKUP_SECONDS: Final[float] = 2.0
COLD_START_RESTRICTION_LOOKUP_SECONDS: Final[float] = 10.0


def resolve_now(*, now: datetime | None = None) -> datetime:
    """Returns `now` normalized to UTC, or the current UTC time when `None`."""
    return datetime.now(UTC) if now is None else ensure_utc_datetime(now)


def resolve_action_now(*, now: datetime | None = None, ctx: GuildContext | None = None) -> datetime:
    """Returns `now` (falling back to `ctx.now`, then current UTC time) normalized to UTC."""
    return resolve_now(now=now if now is not None else (ctx.now if ctx is not None else None))


class UserRestrictionKind(StrEnum):
    """Reasons a guild member is blocked from interacting with the bot."""

    BLOCKED_ROLE = "blocked_role"
    TIMEOUT = "timeout"


@dataclass(frozen=True, slots=True)
class UserRestriction:
    """Represents an active bot interaction restriction for a guild member."""

    kind: UserRestrictionKind
    expires_at: datetime | None = None

    @classmethod
    def blocked_role(cls) -> Self:
        return cls(kind=UserRestrictionKind.BLOCKED_ROLE)

    @classmethod
    def timeout(cls, *, expires_at: datetime) -> Self:
        return cls(kind=UserRestrictionKind.TIMEOUT, expires_at=expires_at)


async def _resolve_guild_member_for_blocklist(
    *,
    guild: discord.Guild | None,
    user_id: int | str,
) -> discord.Member:
    """Fetches a fresh guild member when checking a configured role blocklist."""
    if isinstance(user_id, bool):
        raise RestrictionVerificationError("Failed to verify member roles for role blocklist.")
    if isinstance(user_id, int):
        fetch_id = user_id
    elif isinstance(user_id, str) and user_id.isdigit():
        fetch_id = int(user_id)
    else:
        raise RestrictionVerificationError("Failed to verify member roles for role blocklist.")

    fetch_member = getattr(guild, "fetch_member", None) if guild is not None else None
    if not callable(fetch_member):
        logger.warning(
            "Cannot verify blocked roles for user %s without a guild member fetcher",
            fetch_id,
        )
        raise RestrictionVerificationError("Failed to verify member roles for role blocklist.")

    try:
        member = await fetch_member(fetch_id)
    except (discord.NotFound, discord.HTTPException) as err:
        logger.warning(
            "Failed to fetch guild member %s in guild %s for role blocklist verification",
            fetch_id,
            getattr(guild, "id", None),
            exc_info=True,
        )
        raise RestrictionVerificationError("Failed to verify member roles for role blocklist.") from err

    if member is None or not has_member_role_data(user=member):
        logger.warning(
            "Fetched guild member %s in guild %s without role data for role blocklist verification",
            fetch_id,
            getattr(guild, "id", None),
        )
        raise RestrictionVerificationError("Failed to verify member roles for role blocklist.")
    return member


async def _fetch_server_config_for_restriction(
    *,
    guild_id: int | str | None,
    timeout: float = DEFAULT_SERVER_CONFIG_LOOKUP_SECONDS,
    log_timeout_as_warning: bool = False,
) -> ServerConfig | None:
    if guild_id is None:
        return None
    try:
        return await asyncio.wait_for(
            get_server_config(server_id=guild_id),
            timeout=timeout,
        )
    except TimeoutError as err:
        if log_timeout_as_warning:
            logger.warning("Timed out loading server config for server %s", guild_id, exc_info=True)
        else:
            logger.exception("Failed to load server config for server %s", guild_id)
        raise ServerConfigLookupError("Failed to load server configuration.") from err
    except Exception as err:
        logger.exception("Failed to load server config for server %s", guild_id)
        raise ServerConfigLookupError("Failed to load server configuration.") from err


async def _fetch_active_timeout_for_restriction(
    *,
    guild_id: int | str | None,
    user_id: int | str,
    timeout: float = DEFAULT_TIMEOUT_LOOKUP_SECONDS,
    log_timeout_as_warning: bool = False,
) -> UserTimeout | None:
    if guild_id is None:
        return None
    try:
        return await asyncio.wait_for(
            get_user_timeout(server_id=guild_id, user_id=user_id, curr_time=datetime.now(UTC)),
            timeout=timeout,
        )
    except TimeoutError as err:
        if log_timeout_as_warning:
            logger.warning(
                "Timed out checking active timeout for user %s in server %s",
                user_id,
                guild_id,
                exc_info=True,
            )
        else:
            logger.exception(
                "Failed to check active timeout for user %s in server %s",
                user_id,
                guild_id,
            )
        raise TimeoutLookupError("Failed to verify active timeout status.") from err
    except Exception as err:
        logger.exception(
            "Failed to check active timeout for user %s in server %s",
            user_id,
            guild_id,
        )
        raise TimeoutLookupError("Failed to verify active timeout status.") from err


def _extract_restriction_user_id(*, user: object) -> int | str:
    user_id = user if (isinstance(user, int) and not isinstance(user, bool)) else getattr(user, "id", None)
    if user_id is None or isinstance(user, bool) or isinstance(user_id, bool):
        raise ValueError("user must provide an id")
    return user_id


def _resolve_numeric_snowflake(*, value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def peek_user_restriction(
    *,
    guild_id: int | str | None,
    user: object,
    curr_time: datetime | None = None,
) -> tuple[bool, UserRestriction | None]:
    """Synchronously checks cached restriction state, returning `(cache_hit, restriction_or_none)`."""
    if guild_id is None:
        return True, None

    user_id = _extract_restriction_user_id(user=user)
    server_id = _resolve_numeric_snowflake(value=guild_id)
    numeric_user_id = _resolve_numeric_snowflake(value=user_id)
    if server_id is None or numeric_user_id is None:
        return False, None

    config = peek_cached_server_config(server_id=server_id)
    if config is None:
        return False, None

    if config.blocked_role_ids:
        if not has_member_role_data(user=user):
            return False, None
        if is_role_blocked(user=user, blocked_role_ids=config.blocked_role_ids):
            return True, UserRestriction.blocked_role()

    found_timeout, active_timeout = peek_cached_user_timeout(
        server_id=server_id,
        user_id=numeric_user_id,
        curr_time=resolve_now(now=curr_time),
    )
    if not found_timeout:
        return False, None
    if active_timeout is not None:
        return True, UserRestriction.timeout(expires_at=active_timeout.expires_at)
    return True, None


async def warm_user_restriction_cache(
    *,
    guild_id: int,
    curr_time: datetime | None = None,
    timeout: float = COLD_START_RESTRICTION_LOOKUP_SECONDS,
) -> None:
    """Best-effort concurrent warmup of `ServerConfig` and `UserTimeout` caches for `guild_id`."""
    resolved_now = resolve_now(now=curr_time)
    results = await asyncio.gather(
        asyncio.wait_for(get_server_config(server_id=guild_id), timeout=timeout),
        asyncio.wait_for(
            get_cached_server_timeouts(server_id=guild_id, curr_time=resolved_now),
            timeout=timeout,
        ),
        return_exceptions=True,
    )
    for item in results:
        if isinstance(item, asyncio.CancelledError):
            raise item
        if isinstance(item, BaseException):
            logger.warning(
                "Best-effort restriction cache warmup failed for server %s",
                guild_id,
                exc_info=item,
            )


async def check_user_restriction(
    *,
    guild_id: int | str | None,
    user: object,
    config: ServerConfig | None = None,
    guild: discord.Guild | None = None,
    refresh_member: bool = False,
    timeout: float | None = None,
    log_timeout_as_warning: bool = False,
) -> UserRestriction | None:
    """Checks whether `user` is restricted via a blocked role or active timeout in `guild_id`.

    Blocked roles take precedence over active timeouts. Returns None outside a guild.
    Raises ServerConfigLookupError, TimeoutLookupError, or RestrictionVerificationError on lookup failures.
    """
    if guild_id is None:
        return None

    user_id = _extract_restriction_user_id(user=user)
    config_timeout = DEFAULT_SERVER_CONFIG_LOOKUP_SECONDS if timeout is None else timeout
    timeout_lookup_timeout = DEFAULT_TIMEOUT_LOOKUP_SECONDS if timeout is None else timeout

    if config is not None:
        if config.blocked_role_ids:
            role_subject: object = user
            if refresh_member or not has_member_role_data(user=user):
                role_subject = await _resolve_guild_member_for_blocklist(guild=guild, user_id=user_id)
            if is_role_blocked(user=role_subject, blocked_role_ids=config.blocked_role_ids):
                return UserRestriction.blocked_role()
        active_timeout = await _fetch_active_timeout_for_restriction(
            guild_id=guild_id,
            user_id=user_id,
            timeout=timeout_lookup_timeout,
            log_timeout_as_warning=log_timeout_as_warning,
        )
    else:
        resolved_config, active_timeout = await asyncio.gather(
            _fetch_server_config_for_restriction(
                guild_id=guild_id,
                timeout=config_timeout,
                log_timeout_as_warning=log_timeout_as_warning,
            ),
            _fetch_active_timeout_for_restriction(
                guild_id=guild_id,
                user_id=user_id,
                timeout=timeout_lookup_timeout,
                log_timeout_as_warning=log_timeout_as_warning,
            ),
        )
        if resolved_config is not None and resolved_config.blocked_role_ids:
            role_subject = user
            if refresh_member or not has_member_role_data(user=user):
                role_subject = await _resolve_guild_member_for_blocklist(guild=guild, user_id=user_id)
            if is_role_blocked(user=role_subject, blocked_role_ids=resolved_config.blocked_role_ids):
                return UserRestriction.blocked_role()

    if active_timeout is not None:
        return UserRestriction.timeout(expires_at=active_timeout.expires_at)
    return None


async def get_embed_color(*, guild_id: int | None) -> int:
    """Returns the configured embed hex color for `guild_id`, or the default color."""
    if guild_id is None:
        return DEFAULT_EMBED_COLOR.hex_value
    try:
        config = await get_server_config(server_id=guild_id)
        return config.embed_color.hex_value
    except Exception:
        logger.warning(
            "Failed to load server config embed color for server %s; using default",
            guild_id,
            exc_info=True,
        )
        return DEFAULT_EMBED_COLOR.hex_value


async def authorize_server_admin(
    *,
    guild_id: int,
    user: discord.User | discord.Member,
) -> ServerConfig:
    """Loads server config and verifies whether `user` is authorized for server admin actions.

    Raises `AdminPermissionError` when `user` lacks server admin access.
    """
    config = await get_server_config(server_id=guild_id)
    if not is_server_admin(user=user, admin_role_ids=config.admin_role_ids):
        raise AdminPermissionError()
    return config


def is_role_at_or_above(*, role: discord.Role, other: discord.Role) -> bool:
    """Returns True when `role` is at or above `other` in guild role hierarchy."""
    if isinstance(role, discord.Role) and isinstance(other, discord.Role):
        return role >= other
    return role.position >= other.position
