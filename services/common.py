import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.constants import DEFAULT_EMBED_COLOR
from db.errors import AccessCheckLookupError
from db.models import ServerConfig, UserTimeout
from db.server_config import get_server_config
from db.timeouts import DEFAULT_TIMEOUT_LOOKUP_SECONDS, fetch_active_timeout, get_active_user_timeout
from services.errors import AdminPermissionError
from utils.perms import has_any_role, has_member_role_data, is_server_admin

logger = logging.getLogger(__name__)

UserRestrictionReason = Literal["timeout", "blocked_role"]


@dataclass(frozen=True, slots=True)
class UserAccessRestriction:
    """Represents an active server-scoped restriction preventing bot interaction."""

    reason: UserRestrictionReason
    expires_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.reason == "timeout" and self.expires_at is None:
            raise ValueError("expires_at is required when reason is 'timeout'")
        if self.reason == "blocked_role" and self.expires_at is not None:
            raise ValueError("expires_at must be None when reason is 'blocked_role'")


def has_live_member_cache(*, guild: discord.Guild | None) -> bool:
    """Returns True only when `guild`'s connection has the Server Members intent enabled."""
    if guild is None:
        return False
    state = getattr(guild, "_state", None)
    intents = getattr(state, "intents", None)
    return getattr(intents, "members", False) is True


async def resolve_guild_member_for_access_check(
    *,
    guild: discord.Guild | None,
    user_id: int | str,
    timeout_seconds: float | None = DEFAULT_TIMEOUT_LOOKUP_SECONDS,
) -> discord.Member | None:
    """Resolves a guild member from cache (when `intents.members` is on) or REST for blocked-role checks."""
    if guild is None or isinstance(user_id, bool):
        return None
    try:
        numeric_user_id = int(user_id)
    except (TypeError, ValueError):
        return None
    if has_live_member_cache(guild=guild):
        member = guild.get_member(numeric_user_id)
        if member is not None:
            return member
    if timeout_seconds is not None and timeout_seconds <= 0:
        raise TimeoutError("Access check timed out before resolving guild member")
    fetch = guild.fetch_member(numeric_user_id)
    try:
        return await asyncio.wait_for(fetch, timeout=timeout_seconds) if timeout_seconds is not None else await fetch
    except discord.NotFound:
        return None


def _remaining_timeout_seconds(*, deadline: float | None) -> float | None:
    """Returns remaining seconds until `deadline`, or None when unbounded."""
    if deadline is None:
        return None
    return deadline - asyncio.get_running_loop().time()


async def _is_blocked_by_role(
    *,
    guild_id: int | str,
    guild: discord.Guild | None,
    user: discord.User | discord.Member | None,
    user_id: int | str,
    blocked_role_ids: list[str],
    deadline: float | None,
) -> bool:
    """Checks `blocked_role_ids`, resolving the guild member when role data is missing and failing closed."""
    if not blocked_role_ids:
        return False

    effective_user: discord.User | discord.Member | None = user
    if not has_member_role_data(user=effective_user):
        remaining = _remaining_timeout_seconds(deadline=deadline)
        try:
            effective_user = await resolve_guild_member_for_access_check(
                guild=guild,
                user_id=user_id,
                timeout_seconds=remaining,
            )
        except Exception as err:
            logger.warning(
                "Failed to resolve member %s in server %s for blocked-role check",
                user_id,
                guild_id,
                exc_info=True,
            )
            raise AccessCheckLookupError("Failed to verify user access restrictions.") from err
        if effective_user is None:
            logger.warning(
                "Failed to resolve member %s in server %s for blocked-role check",
                user_id,
                guild_id,
            )
            raise AccessCheckLookupError("Failed to verify user access restrictions.")

    return has_any_role(user=effective_user, role_ids=blocked_role_ids)


async def get_user_access_restriction(
    *,
    db: AsyncIOMotorDatabase | None,
    guild_id: int | str | None,
    guild: discord.Guild | None = None,
    user: discord.User | discord.Member | None = None,
    user_id: int | str | None = None,
    config: ServerConfig | None = None,
    timeout_seconds: float | None = DEFAULT_TIMEOUT_LOOKUP_SECONDS,
) -> UserAccessRestriction | None:
    """Checks whether a guild user is blocked by role or active timeout.

    Returns None outside a guild or when unrestricted.
    Raises AccessCheckLookupError if loading config, resolving a member for blocked-role checks,
    or checking timeout state fails or exceeds `timeout_seconds`.
    """
    if timeout_seconds is not None and timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")

    effective_user_id = user.id if user_id is None and user is not None else user_id
    if effective_user_id is None:
        raise ValueError("Either user or user_id must be provided")

    if guild_id is None:
        return None

    deadline = asyncio.get_running_loop().time() + timeout_seconds if timeout_seconds is not None else None

    if config is not None:
        did_async_member_resolve = bool(config.blocked_role_ids) and not has_member_role_data(user=user)
        if await _is_blocked_by_role(
            guild_id=guild_id,
            guild=guild,
            user=user,
            user_id=effective_user_id,
            blocked_role_ids=config.blocked_role_ids,
            deadline=deadline,
        ):
            return UserAccessRestriction(reason="blocked_role")
        remaining_timeout = (
            _remaining_timeout_seconds(deadline=deadline) if did_async_member_resolve else timeout_seconds
        )
        if remaining_timeout is not None and remaining_timeout <= 0:
            logger.warning(
                "Access check timed out before timeout lookup for user %s in server %s",
                effective_user_id,
                guild_id,
            )
            raise AccessCheckLookupError("Failed to verify user access restrictions.")
        timeout = await fetch_active_timeout(
            db=db,  # type: ignore[arg-type]
            guild_id=guild_id,
            user_id=effective_user_id,
            timeout_seconds=remaining_timeout,
        )
        return UserAccessRestriction(reason="timeout", expires_at=timeout.expires_at) if timeout is not None else None

    server_id_str = str(guild_id)
    user_id_str = str(effective_user_id)

    async def _load_config_and_timeout() -> tuple[ServerConfig, UserTimeout | None]:
        async with asyncio.TaskGroup() as tg:
            config_task = tg.create_task(get_server_config(db=db, server_id=server_id_str))  # type: ignore[arg-type]
            timeout_task = tg.create_task(
                get_active_user_timeout(db=db, server_id=server_id_str, user_id=user_id_str)  # type: ignore[arg-type]
            )
        return config_task.result(), timeout_task.result()

    try:
        loaded_config, active_timeout = (
            await asyncio.wait_for(_load_config_and_timeout(), timeout=timeout_seconds)
            if timeout_seconds is not None
            else await _load_config_and_timeout()
        )
    except Exception as err:
        logger.warning(
            "Failed to verify user access restrictions for user %s in server %s",
            effective_user_id,
            guild_id,
            exc_info=True,
        )
        raise AccessCheckLookupError("Failed to verify user access restrictions.") from err

    if await _is_blocked_by_role(
        guild_id=guild_id,
        guild=guild,
        user=user,
        user_id=effective_user_id,
        blocked_role_ids=loaded_config.blocked_role_ids,
        deadline=deadline,
    ):
        return UserAccessRestriction(reason="blocked_role")
    if active_timeout is not None:
        return UserAccessRestriction(reason="timeout", expires_at=active_timeout.expires_at)
    return None


async def get_embed_color(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int | None,
) -> int:
    """Returns the configured embed hex color for `guild_id`, or the default color."""
    if guild_id is None:
        return DEFAULT_EMBED_COLOR.hex_value
    try:
        config = await get_server_config(db=db, server_id=str(guild_id))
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
    db: AsyncIOMotorDatabase,
    guild_id: int,
    user: discord.User | discord.Member,
) -> ServerConfig:
    """Loads server config and verifies whether `user` is authorized for server admin actions.

    Raises `AdminPermissionError` when `user` lacks server admin access.
    """
    config = await get_server_config(db=db, server_id=str(guild_id))
    if not is_server_admin(user=user, admin_role_ids=config.admin_role_ids):
        raise AdminPermissionError()
    return config
