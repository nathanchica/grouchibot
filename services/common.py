import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Self

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.constants import DEFAULT_EMBED_COLOR
from db.models import ServerConfig
from db.server_config import fetch_server_config, get_server_config
from db.timeouts import fetch_active_timeout
from services.errors import AdminPermissionError, RestrictionVerificationError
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


async def check_user_restriction(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int | str | None,
    user: object,
    config: ServerConfig | None = None,
    guild: discord.Guild | None = None,
    refresh_member: bool = False,
) -> UserRestriction | None:
    """Checks whether `user` is restricted via a blocked role or active timeout in `guild_id`.

    Blocked roles take precedence over active timeouts. Returns None outside a guild.
    Raises ServerConfigLookupError, TimeoutLookupError, or RestrictionVerificationError on lookup failures.
    """
    if guild_id is None:
        return None

    user_id = user if (isinstance(user, int) and not isinstance(user, bool)) else getattr(user, "id", None)
    if user_id is None or isinstance(user_id, bool):
        raise ValueError("user must provide an id")

    if config is not None:
        if config.blocked_role_ids:
            role_subject: object = user
            if refresh_member or not has_member_role_data(user=user):
                role_subject = await _resolve_guild_member_for_blocklist(guild=guild, user_id=user_id)
            if is_role_blocked(user=role_subject, blocked_role_ids=config.blocked_role_ids):
                return UserRestriction.blocked_role()
        active_timeout = await fetch_active_timeout(
            db=db,
            guild_id=guild_id,
            user_id=user_id,
        )
    else:
        resolved_config, active_timeout = await asyncio.gather(
            fetch_server_config(db=db, guild_id=guild_id),
            fetch_active_timeout(db=db, guild_id=guild_id, user_id=user_id),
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


def is_role_at_or_above(*, role: discord.Role, other: discord.Role) -> bool:
    """Returns True when `role` is at or above `other` in guild role hierarchy."""
    if isinstance(role, discord.Role) and isinstance(other, discord.Role):
        return role >= other
    return role.position >= other.position
