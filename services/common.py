import asyncio
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

import discord
from pydantic import TypeAdapter, ValidationError

from data.common.validators import DataInputModel, ensure_utc_datetime
from data.server_config.constants import DEFAULT_EMBED_COLOR
from data.server_config.models import ServerConfig
from data.server_config.queries import get_server_config
from data.timeout.models import UserTimeout
from data.timeout.queries import get_user_timeout
from services.context import GuildContext
from services.errors import (
    AdminPermissionError,
    RestrictionVerificationError,
    ServerConfigLookupError,
    ServiceError,
    TimeoutLookupError,
)
from utils.perms import has_member_role_data, is_role_blocked, is_server_admin
from utils.user import is_guild_chunked
from utils.validation import is_strict_int

logger = logging.getLogger(__name__)

# Keep default lookups at 2s so undeferred Discord interactions fail fast inside the 3s response window;
# autocomplete reserves 0.75s for restriction checks (paired with 1.25s handler lookup = 2.0s total);
# deferred interactions and non-interaction Gateway events pass the 10s cold-start timeout.
DEFAULT_SERVER_CONFIG_LOOKUP_SECONDS: Final[float] = 2.0
DEFAULT_TIMEOUT_LOOKUP_SECONDS: Final[float] = 2.0
AUTOCOMPLETE_RESTRICTION_LOOKUP_SECONDS: Final[float] = 0.75
COLD_START_RESTRICTION_LOOKUP_SECONDS: Final[float] = 10.0


def resolve_now(*, curr_time: datetime | None = None) -> datetime:
    """Returns `curr_time` normalized to UTC, or the current UTC time when `None`."""
    return datetime.now(UTC) if curr_time is None else ensure_utc_datetime(curr_time)


def resolve_action_now(*, curr_time: datetime | None = None, ctx: GuildContext | None = None) -> datetime:
    """Returns `curr_time` (falling back to `ctx.curr_time`, then current UTC time) normalized to UTC."""
    return resolve_now(curr_time=curr_time if curr_time is not None else (ctx.curr_time if ctx is not None else None))


def extract_int_ctx(*, ctx: Mapping[str, object], key: str, default: int) -> int:
    """Returns an int context value from a Pydantic error `ctx` dict, rejecting booleans."""
    raw = ctx.get(key)
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    return default


def extract_optional_int_ctx(*, ctx: Mapping[str, object], key: str, default: int | None = None) -> int | None:
    """Returns an optional int context value, preserving explicit `None` and rejecting booleans."""
    if key not in ctx:
        return default
    raw = ctx[key]
    if raw is None:
        return None
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    return default


def extract_str_ctx(*, ctx: Mapping[str, object], key: str, default: str = "") -> str:
    """Returns a string context value from a Pydantic error `ctx` dict, falling back to `default`."""
    raw = ctx.get(key)
    return raw if isinstance(raw, str) else default


def extract_optional_str_ctx(*, ctx: Mapping[str, object], key: str) -> str | None:
    """Returns an optional string context value from a Pydantic error `ctx` dict."""
    raw = ctx.get(key)
    return raw if isinstance(raw, str) else None


def map_pydantic_validation_error[ErrT: ServiceError[Any, Any]](
    *,
    error: ValidationError,
    map_entry: Callable[[str, Mapping[str, object]], ErrT | None],
) -> tuple[ErrT, ...] | None:
    """Maps all entries in a `ValidationError` into deduplicated domain errors, or `None` on caller bugs."""
    # Step 1: Read collected Pydantic error entries; return None when empty.
    errors = error.errors()
    if not errors:
        return None

    # Step 2: Translate every entry via map_entry; abort with None if any entry is unmapped
    # so programmer bugs (missing fields, extra fields, wrong types) are never masked.
    mapped: list[ErrT] = []
    seen_keys: set[tuple[object, object]] = set()
    for entry in errors:
        raw_type = entry["type"]
        raw_ctx = entry.get("ctx")
        ctx = raw_ctx if isinstance(raw_ctx, Mapping) else {}
        domain_error = map_entry(raw_type, ctx)
        if domain_error is None:
            return None

        # Step 3: Deduplicate identical domain errors while preserving field order.
        dedupe_key = (domain_error.code, domain_error.context)
        if dedupe_key not in seen_keys:
            seen_keys.add(dedupe_key)
            mapped.append(domain_error)

    return tuple(mapped)


def validate_field_with_adapter[ValueT, ErrT: ServiceError[Any, Any]](
    *,
    adapter: TypeAdapter[ValueT],
    value: object,
    map_error: Callable[[ValidationError], tuple[ErrT, ...] | None],
) -> ValueT:
    """Validates a single value with `adapter`, raising the first mapped domain error on user-input failure."""
    try:
        return adapter.validate_python(value)
    except ValidationError as err:
        mapped = map_error(err)
        if mapped:
            raise mapped[0] from err
        raise


class ServiceInputModel(DataInputModel):
    """Strict, frozen Pydantic base model for validating service-layer inputs."""


@dataclass(frozen=True, slots=True)
class BlockedRoleRestriction:
    """Represents an active bot interaction restriction due to a server-blocked role."""


@dataclass(frozen=True, slots=True)
class TimeoutRestriction:
    """Represents an active bot interaction restriction due to a timed-out user."""

    expires_at: datetime


type UserRestriction = BlockedRoleRestriction | TimeoutRestriction


async def _resolve_guild_member_for_blocklist(
    *,
    guild: discord.Guild | None,
    user_id: int,
    timeout: float | None = None,
) -> discord.Member:
    """Resolves a guild member from live cache first, falling back to REST when checking a configured role blocklist."""
    # Reject booleans or non-int IDs fail-closed before calling fetch_member.
    if not is_strict_int(user_id):
        raise RestrictionVerificationError("Failed to verify member roles for role blocklist.")

    if guild is None:
        logger.warning(
            "Cannot verify blocked roles for user %s without a guild member fetcher",
            user_id,
        )
        raise RestrictionVerificationError("Failed to verify member roles for role blocklist.")

    # Prefer the live member cache updated by GUILD_MEMBER_UPDATE before falling back to REST.
    get_member = getattr(guild, "get_member", None)
    if callable(get_member):
        cached = get_member(user_id)
        if isinstance(cached, discord.Member) and has_member_role_data(user=cached):
            return cached
        # On a chunked guild, a cache miss means the user is not a member; fail closed without a 404 REST call.
        # Still fall through to REST when a cached member lacks role data so we can fetch full roles.
        if cached is None and is_guild_chunked(guild=guild):
            logger.warning(
                "Member %s not found in chunked guild %s for role blocklist verification",
                user_id,
                getattr(guild, "id", None),
            )
            raise RestrictionVerificationError("Failed to verify member roles for role blocklist.")

    if not callable(getattr(guild, "fetch_member", None)):
        logger.warning(
            "Cannot verify blocked roles for user %s without a guild member fetcher",
            user_id,
        )
        raise RestrictionVerificationError("Failed to verify member roles for role blocklist.")

    if timeout is not None and timeout <= 0:
        logger.warning(
            "Timed out before fetching guild member %s in guild %s for role blocklist verification",
            user_id,
            getattr(guild, "id", None),
        )
        raise RestrictionVerificationError("Failed to verify member roles for role blocklist.")

    try:
        fetch_coro = guild.fetch_member(user_id)
        member = await (asyncio.wait_for(fetch_coro, timeout=timeout) if timeout is not None else fetch_coro)
    except (TimeoutError, discord.NotFound, discord.HTTPException) as err:
        logger.warning(
            "Failed to fetch guild member %s in guild %s for role blocklist verification",
            user_id,
            getattr(guild, "id", None),
            exc_info=None if isinstance(err, TimeoutError) else True,
        )
        raise RestrictionVerificationError("Failed to verify member roles for role blocklist.") from err

    if not has_member_role_data(user=member):
        logger.warning(
            "Fetched guild member %s in guild %s without role data for role blocklist verification",
            user_id,
            getattr(guild, "id", None),
        )
        raise RestrictionVerificationError("Failed to verify member roles for role blocklist.")
    return member


async def _fetch_server_config_for_restriction(
    *,
    guild_id: int | None,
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
            logger.warning("Timed out loading server config for server %s", guild_id)
        else:
            logger.exception("Failed to load server config for server %s", guild_id)
        raise ServerConfigLookupError("Failed to load server configuration.") from err
    except Exception as err:
        logger.exception("Failed to load server config for server %s", guild_id)
        raise ServerConfigLookupError("Failed to load server configuration.") from err


async def _fetch_active_timeout_for_restriction(
    *,
    guild_id: int | None,
    user_id: int,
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


def _extract_restriction_user_id(*, user: object) -> int:
    # Accept a raw integer user ID directly, while rejecting booleans and objects missing an ID.
    if is_strict_int(user):
        return user
    if isinstance(user, bool):
        raise ValueError("user must provide an id")
    user_id: object = getattr(user, "id", None)
    if user_id is None or isinstance(user_id, bool):
        raise ValueError("user must provide an id")
    # Fail closed when an object exposes a non-int .id attribute (e.g. a string, float, or unconfigured mock).
    if is_strict_int(user_id):
        return user_id
    raise RestrictionVerificationError("Failed to verify member roles for role blocklist.")


async def check_user_restriction(
    *,
    guild_id: int | None,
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
    started = time.monotonic() if timeout is not None else None

    def _remaining_timeout() -> float | None:
        if timeout is None or started is None:
            return None
        return max(0.0, timeout - (time.monotonic() - started))

    if config is not None:
        if config.blocked_role_ids:
            role_subject: object = user
            if refresh_member or not has_member_role_data(user=user):
                role_subject = await _resolve_guild_member_for_blocklist(
                    guild=guild,
                    user_id=user_id,
                    timeout=_remaining_timeout(),
                )
            if is_role_blocked(user=role_subject, blocked_role_ids=config.blocked_role_ids):
                return BlockedRoleRestriction()
        remaining = _remaining_timeout()
        active_timeout = await _fetch_active_timeout_for_restriction(
            guild_id=guild_id,
            user_id=user_id,
            timeout=timeout_lookup_timeout if remaining is None else remaining,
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
                role_subject = await _resolve_guild_member_for_blocklist(
                    guild=guild,
                    user_id=user_id,
                    timeout=_remaining_timeout(),
                )
            if is_role_blocked(user=role_subject, blocked_role_ids=resolved_config.blocked_role_ids):
                return BlockedRoleRestriction()

    if active_timeout is not None:
        return TimeoutRestriction(expires_at=active_timeout.expires_at)
    return None


async def check_user_timeout_only(
    *,
    guild_id: int | None,
    user: object,
    timeout: float | None = None,
    log_timeout_as_warning: bool = False,
) -> TimeoutRestriction | None:
    """Checks whether `user` has an active timeout in `guild_id`, bypassing server blocked roles.

    Returns None outside a guild or when no timeout is active.
    Raises TimeoutLookupError on lookup failure or RestrictionVerificationError on an invalid user ID.
    """
    if guild_id is None:
        return None

    user_id = _extract_restriction_user_id(user=user)
    timeout_lookup_timeout = DEFAULT_TIMEOUT_LOOKUP_SECONDS if timeout is None else timeout
    active_timeout = await _fetch_active_timeout_for_restriction(
        guild_id=guild_id,
        user_id=user_id,
        timeout=timeout_lookup_timeout,
        log_timeout_as_warning=log_timeout_as_warning,
    )
    if active_timeout is not None:
        return TimeoutRestriction(expires_at=active_timeout.expires_at)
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
    # Fall back to .position for mock role objects that do not implement rich ordering.
    try:
        return role >= other
    except TypeError:
        return role.position >= other.position
