import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Self

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from data.config.queries import get_server_config as pg_get_server_config
from data.timeout.queries import get_user_timeout as pg_get_user_timeout
from db.constants import DEFAULT_EMBED_COLOR
from db.errors import ServerConfigLookupError, TimeoutLookupError
from db.models import ServerConfig, UserTimeout
from db.server_config import DEFAULT_SERVER_CONFIG_LOOKUP_SECONDS, fetch_server_config, get_server_config
from db.timeouts import DEFAULT_TIMEOUT_LOOKUP_SECONDS, fetch_active_timeout
from services.data_adapters import to_server_config, to_user_timeout
from services.errors import AdminPermissionError, RestrictionVerificationError
from utils.experimentation import FeatureFlag, is_feature_enabled
from utils.perms import has_member_role_data, is_role_blocked, is_server_admin

logger = logging.getLogger(__name__)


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
    db: AsyncIOMotorDatabase | None,
    guild_id: int | str | None,
    use_postgres: bool = False,
) -> ServerConfig | None:
    if not (use_postgres or is_feature_enabled(FeatureFlag.USE_POSTGRES)):
        return await fetch_server_config(db=db, guild_id=guild_id)
    if guild_id is None:
        return None
    try:
        pg_config = await asyncio.wait_for(
            pg_get_server_config(server_id=guild_id),
            timeout=DEFAULT_SERVER_CONFIG_LOOKUP_SECONDS,
        )
        return to_server_config(config=pg_config)
    except Exception as err:
        logger.exception("Failed to load server config for server %s", guild_id)
        raise ServerConfigLookupError("Failed to load server configuration.") from err


async def _fetch_active_timeout_for_restriction(
    *,
    db: AsyncIOMotorDatabase | None,
    guild_id: int | str | None,
    user_id: int | str,
    use_postgres: bool = False,
) -> UserTimeout | None:
    if not (use_postgres or is_feature_enabled(FeatureFlag.USE_POSTGRES)):
        return await fetch_active_timeout(db=db, guild_id=guild_id, user_id=user_id)
    if guild_id is None:
        return None
    try:
        pg_timeout = await asyncio.wait_for(
            pg_get_user_timeout(server_id=guild_id, user_id=user_id, curr_time=datetime.now(UTC)),
            timeout=DEFAULT_TIMEOUT_LOOKUP_SECONDS,
        )
        return None if pg_timeout is None else to_user_timeout(timeout=pg_timeout)
    except Exception as err:
        logger.exception(
            "Failed to check active timeout for user %s in server %s",
            user_id,
            guild_id,
        )
        raise TimeoutLookupError("Failed to verify active timeout status.") from err


async def _load_server_config(
    *,
    db: AsyncIOMotorDatabase | None,
    server_id: str,
    use_postgres: bool = False,
) -> ServerConfig:
    if use_postgres or is_feature_enabled(FeatureFlag.USE_POSTGRES):
        return to_server_config(config=await pg_get_server_config(server_id=server_id))
    return await get_server_config(db=db, server_id=server_id)


async def check_user_restriction(
    *,
    db: AsyncIOMotorDatabase | None,
    guild_id: int | str | None,
    user: object,
    config: ServerConfig | None = None,
    guild: discord.Guild | None = None,
    refresh_member: bool = False,
    use_postgres: bool = False,
) -> UserRestriction | None:
    """Checks whether `user` is restricted via a blocked role or active timeout in `guild_id`.

    Blocked roles take precedence over active timeouts. Returns None outside a guild.
    Raises ServerConfigLookupError, TimeoutLookupError, or RestrictionVerificationError on lookup failures.
    """
    if guild_id is None:
        return None

    user_id = user if (isinstance(user, int) and not isinstance(user, bool)) else getattr(user, "id", None)
    if user_id is None or isinstance(user, bool) or isinstance(user_id, bool):
        raise ValueError("user must provide an id")

    if config is not None:
        if config.blocked_role_ids:
            role_subject: object = user
            if refresh_member or not has_member_role_data(user=user):
                role_subject = await _resolve_guild_member_for_blocklist(guild=guild, user_id=user_id)
            if is_role_blocked(user=role_subject, blocked_role_ids=config.blocked_role_ids):
                return UserRestriction.blocked_role()
        active_timeout = await _fetch_active_timeout_for_restriction(
            db=db,
            guild_id=guild_id,
            user_id=user_id,
            use_postgres=use_postgres,
        )
    else:
        resolved_config, active_timeout = await asyncio.gather(
            _fetch_server_config_for_restriction(db=db, guild_id=guild_id, use_postgres=use_postgres),
            _fetch_active_timeout_for_restriction(db=db, guild_id=guild_id, user_id=user_id, use_postgres=use_postgres),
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


async def get_embed_color(
    *,
    db: AsyncIOMotorDatabase | None,
    guild_id: int | None,
    use_postgres: bool = False,
) -> int:
    """Returns the configured embed hex color for `guild_id`, or the default color."""
    if guild_id is None:
        return DEFAULT_EMBED_COLOR.hex_value
    try:
        config = await _load_server_config(db=db, server_id=str(guild_id), use_postgres=use_postgres)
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
    db: AsyncIOMotorDatabase | None,
    guild_id: int,
    user: discord.User | discord.Member,
    use_postgres: bool = False,
) -> ServerConfig:
    """Loads server config and verifies whether `user` is authorized for server admin actions.

    Raises `AdminPermissionError` when `user` lacks server admin access.
    """
    config = await _load_server_config(db=db, server_id=str(guild_id), use_postgres=use_postgres)
    if not is_server_admin(user=user, admin_role_ids=config.admin_role_ids):
        raise AdminPermissionError()
    return config


def is_role_at_or_above(*, role: discord.Role, other: discord.Role) -> bool:
    """Returns True when `role` is at or above `other` in guild role hierarchy."""
    if isinstance(role, discord.Role) and isinstance(other, discord.Role):
        return role >= other
    return role.position >= other.position
